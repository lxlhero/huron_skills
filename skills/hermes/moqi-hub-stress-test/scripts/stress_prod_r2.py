#!/usr/bin/env python3
"""墨契 Hub 生产环境第二轮压测驱动器（round2）。

相比 v2 的新增：
- 上传 5xx(502/503/504)/网络异常：指数退避重试，最多 --upload-retries 次
- 创建任务：同一 Idempotency-Key 重试（Hub 幂等返回原 task_id，避免重复提交）
- 记录每次尝试的原始错误（attempts），区分首次提交成功 / 重试后成功
- 并发按 --stages 分档提升（如 50:900,100:900,150:900,200:0）
- 单任务超时（默认 10800s）后转后台 tail 跟踪，不占用在途并发、不补发
- 每 15 分钟写阶段报告与异常告警（round2_reports/）
- 独立结果文件，不覆盖第一轮
"""
import argparse, io, json, os, random, signal, sys, time, uuid, zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from pathlib import Path
import httpx

TERMINAL_STATUSES = ('succeeded', 'failed', 'canceled', 'cancelled',
                     'partial_failed', 'partial_success')
RETRYABLE_HTTP = (502, 503, 504)

NVIDIA_PKG = Path('/Users/huron/Downloads/Hub-V6-1219/Hub-V6-1219-交付包-20261220/pkg')
NVIDIA_SAMPLES = NVIDIA_PKG / 'samples' / 'all31'
C550_TK = Path('/Users/huron/Downloads/C550-V6-20261221/C550-V6-20261221/toolkit')

NVIDIA_MAP = {
    'af3score': 'af3score', 'bindcraft': 'bindcraft', 'bindcraft2': 'bindcraft2',
    'boltz2': 'boltz2-nvidia', 'carbonara': 'carbonara', 'chai-1': 'chai-1',
    'colabfold': 'colabfold', 'dssp': 'dssp', 'esm3': 'esm3',
    'evodiff': 'evodiff', 'foldseek': 'foldseek', 'freesasa': 'freesasa',
    'gemmi': 'gemmi', 'igfold': 'igfold', 'iggm': 'iggm',
    'ligandmpnn': 'ligandmpnn', 'mol-1': 'mol-1', 'molprobity': 'molprobity',
    'openfold3': 'openfold3', 'ppiflow': 'ppiflow', 'protein-generator': 'protein-generator',
    'pyrosetta': 'pyrosetta', 'rfd4-proteina': 'rfd4-proteina', 'rfdiffusion2': 'rfdiffusion2',
    'rfdiffusion3': 'rfdiffusion3', 'tfold': 'tfold', 'us-align': 'us-align',
    'antifold': 'antifold', 'esmfold2': 'esmfold2-nvidia',
}
C550_MODELS = [
    'alame', 'alphafold3', 'ankh3', 'antifold-c550', 'bindcraft2-c550', 'boltz2',
    'boltzgen', 'ceno', 'chai-1-c550', 'colabfold-c550', 'deepfri', 'esm2',
    'esmfold2', 'esmif1', 'evo2', 'igfold-c550', 'ligandmpnn-c550', 'mace',
    'mattersim', 'msatransformer', 'nise-c550', 'openfold', 'promptir', 'proteinbert',
    'proteinmpnn', 'protenix', 'protrans', 'rfantibody', 'rfd4-proteina-c550',
    'rfdiffusion', 'rfdiffusion3-c550', 'rosettafold', 'vasp',
]


def get_token():
    tok = os.environ.get('HUB_TOKEN') or os.environ.get('MOQI_HUB_TOKEN')
    if not tok:
        p = Path.home() / '.hermes' / 'secrets' / 'moqi_hub_token'
        if p.exists():
            tok = p.read_text().strip()
    if not tok:
        sys.exit('缺少 HUB_TOKEN')
    return tok


def make_nvidia_zip(name):
    d = NVIDIA_SAMPLES / name / 'success'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(d):
            for fn in sorted(files):
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, d)
                zi = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
                zi.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(zi, open(p, 'rb').read())
    return buf.getvalue()


def load_models():
    models = []
    with open(NVIDIA_SAMPLES / 'manifest.json') as f:
        manifest = json.load(f)['models']
    for name, hid in NVIDIA_MAP.items():
        params = manifest[name]['cases'][0]['request']['parameters']
        models.append((hid, params, make_nvidia_zip(name)))
    for m in C550_MODELS:
        params = json.loads((C550_TK / m / 'parameters.json').read_text())
        zb = (C550_TK / m / 'samples.zip').read_bytes()
        models.append((m, params, zb))
    return models


def _is_network_exc(e):
    return isinstance(e, (httpx.TimeoutException, httpx.TransportError, OSError))


def submit_one(client, model, params, zip_bytes, upload_retries=3, task_retries=3,
               backoff_base=1.0):
    """一次完整提交（含上传重试 + 任务创建幂等重试）。返回记录字典。"""
    attempts = []
    t_start = time.time()
    # ---- upload ----
    upload_id = None
    for i in range(upload_retries + 1):
        t0 = time.time()
        try:
            r = client.post(f'/hub/v2/models/{model}/uploads',
                            files=[('directory', ('samples.zip', zip_bytes, 'application/zip'))])
            lat = round(time.time() - t0, 3)
            if r.status_code == 201:
                up = r.json()
                upload_id = up.get('upload_id')
                attempts.append({'stage': 'upload', 'attempt': i + 1, 'ok': True,
                                 'http': 201, 'latency_s': lat, 'ts': t0})
                break
            attempts.append({'stage': 'upload', 'attempt': i + 1, 'ok': False,
                             'http': r.status_code, 'body': r.text[:250],
                             'latency_s': lat, 'ts': t0})
            retryable = r.status_code in RETRYABLE_HTTP
        except Exception as e:
            lat = round(time.time() - t0, 3)
            attempts.append({'stage': 'upload', 'attempt': i + 1, 'ok': False,
                             'http': None, 'error': f'{type(e).__name__}: {str(e)[:200]}',
                             'latency_s': lat, 'ts': t0})
            retryable = _is_network_exc(e)
        if not retryable or i >= upload_retries:
            return dict(ok=False, task_id=None,
                        submit_err=(f"upload_http_{attempts[-1]['http']}"
                                    if attempts[-1].get('http') else 'upload_exception'),
                        submit_msg=(attempts[-1].get('body') or attempts[-1].get('error') or '')[:250],
                        submit_latency_s=round(time.time() - t_start, 3),
                        attempts=attempts, first_attempt_ok=False,
                        retries_used=len(attempts) - 1, upload_id=None)
        time.sleep(backoff_base * (2 ** i) + random.uniform(0, 0.3))

    # ---- task create (idempotency-key keeps retries safe) ----
    idem = f'r2-{model}-{uuid.uuid4().hex}'
    body = {'upload_id': upload_id, 'parameters': params}
    task_id = None
    for i in range(task_retries + 1):
        t0 = time.time()
        try:
            r = client.post(f'/hub/v2/models/{model}/tasks', json=body,
                            headers={'Idempotency-Key': idem})
            lat = round(time.time() - t0, 3)
            if r.status_code in (200, 202):
                task_id = r.json().get('task_id')
                attempts.append({'stage': 'task', 'attempt': i + 1, 'ok': True,
                                 'http': r.status_code, 'latency_s': lat, 'ts': t0,
                                 'idempotency_key': idem})
                break
            attempts.append({'stage': 'task', 'attempt': i + 1, 'ok': False,
                             'http': r.status_code, 'body': r.text[:250],
                             'latency_s': lat, 'ts': t0})
            retryable = r.status_code in RETRYABLE_HTTP or r.status_code >= 500
            if r.status_code == 409:
                # idempotency conflict (same key different body) -> do not retry
                retryable = False
        except Exception as e:
            lat = round(time.time() - t0, 3)
            attempts.append({'stage': 'task', 'attempt': i + 1, 'ok': False,
                             'http': None, 'error': f'{type(e).__name__}: {str(e)[:200]}',
                             'latency_s': lat, 'ts': t0})
            retryable = _is_network_exc(e)
        if not retryable or i >= task_retries:
            return dict(ok=False, task_id=None,
                        submit_err=(f"task_http_{attempts[-1]['http']}"
                                    if attempts[-1].get('http') else 'task_exception'),
                        submit_msg=(attempts[-1].get('body') or attempts[-1].get('error') or '')[:250],
                        submit_latency_s=round(time.time() - t_start, 3),
                        attempts=attempts,
                        first_attempt_ok=len(attempts) == 2 and all(a.get('ok') for a in attempts),
                        retries_used=len(attempts) - 2, upload_id=upload_id)
        time.sleep(backoff_base * (2 ** i) + random.uniform(0, 0.3))

    first_ok = len(attempts) == 2 and all(a.get('ok') for a in attempts)
    return dict(ok=bool(task_id), task_id=task_id, submit_err=None if task_id else 'task_no_id',
                submit_msg='' if task_id else 'task create returned no task_id',
                submit_latency_s=round(time.time() - t_start, 3),
                attempts=attempts, first_attempt_ok=first_ok,
                retries_used=max(0, len(attempts) - 2), upload_id=upload_id)


def poll_one(client, model, tid):
    try:
        r = client.get(f'/hub/v2/models/{model}/tasks/{tid}', timeout=30)
        if r.status_code != 200:
            return {'error': f'http_{r.status_code}'}
        t = r.json()
        st = t.get('status')
        if st in TERMINAL_STATUSES:
            out = {'status': st}
            batch = {k: t.get(k) for k in ('finished', 'success', 'total') if t.get(k) is not None}
            if batch:
                out['batch'] = batch
            try:
                rr = client.get(f'/hub/v2/models/{model}/tasks/{tid}/result', timeout=60)
                if rr.status_code == 200:
                    items = rr.json().get('results', [])
                    if items:
                        out['error_code'] = items[0].get('error_code')
                        out['error_msg'] = (items[0].get('message') or '')[:300]
                    else:
                        out['error_code'] = None
            except Exception:
                pass
            return out
        return {'status': st}
    except Exception as e:
        return {'error': str(e)[:150]}


def parse_stages(s):
    stages = []
    for part in s.split(','):
        part = part.strip()
        if not part:
            continue
        c, d = part.split(':')
        stages.append((int(c), float(d)))
    return stages


def current_stage(stages, elapsed):
    acc = 0.0
    for idx, (conc, dur) in enumerate(stages):
        if dur <= 0 or elapsed < acc + dur:
            return idx, conc
        acc += dur
    return len(stages) - 1, stages[-1][0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base-url', default='https://moqi.intern-ai.org.cn')
    ap.add_argument('--total', type=int, default=10000)
    ap.add_argument('--max-concurrency', type=int, default=200)
    ap.add_argument('--interval', type=float, default=2.0)
    ap.add_argument('--task-timeout', type=float, default=10800.0)
    ap.add_argument('--stages', default='50:900,100:900,150:900,200:0')
    ap.add_argument('--submit-workers', type=int, default=12)
    ap.add_argument('--poll-workers', type=int, default=48)
    ap.add_argument('--upload-retries', type=int, default=3)
    ap.add_argument('--task-retries', type=int, default=3)
    ap.add_argument('--backoff-base', type=float, default=1.0)
    ap.add_argument('--report-dir', default='/Users/huron/Downloads/Hub-V6-1219/round2_reports')
    ap.add_argument('--report-interval', type=float, default=900.0)
    ap.add_argument('--result', default='prod-stress-r2.jsonl')
    ap.add_argument('--resume', action='store_true')
    ap.add_argument('--smoke', action='store_true')
    ap.add_argument('--only-models', default='', help='可选：仅用逗号分隔的模型名（冒烟测试用）')
    args = ap.parse_args()

    stages = parse_stages(args.stages)
    token = get_token()
    result_path = Path(args.result)
    journal_path = result_path.with_suffix('.inflight.json')
    meta_path = result_path.with_suffix('.meta.json')
    tail_path = result_path.with_suffix('.tail.json')
    tail_results_path = result_path.with_suffix('.tail.jsonl')
    progress_path = Path('stress_r2_progress.json')
    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)

    existing = []
    if result_path.exists() and result_path.stat().st_size > 0:
        if not args.resume:
            sys.exit(f'{result_path} 已存在；加 --resume 续跑，或先删除后启动')
        with open(result_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        existing.append(json.loads(line))
                    except Exception:
                        pass

    done_ids = {r.get('task_id') for r in existing if r.get('task_id')}
    in_flight = {}
    if args.resume and journal_path.exists():
        try:
            for rec in json.loads(journal_path.read_text()):
                tid = rec.get('task_id')
                if not tid or tid in done_ids or tid in in_flight:
                    continue
                rec.pop('last_poll', None)
                rec['status'] = 'queued'
                rec['resumed'] = rec.get('resumed', 0) + 1
                in_flight[tid] = rec
        except Exception as e:
            print(f'读取在途日志失败（忽略）: {e}', flush=True)

    tail_tasks = {}
    if args.resume and tail_path.exists():
        try:
            for rec in json.loads(tail_path.read_text()):
                tid = rec.get('task_id')
                if tid and tid not in done_ids:
                    tail_tasks[tid] = rec
        except Exception as e:
            print(f'读取 tail 日志失败（忽略）: {e}', flush=True)

    if args.resume and meta_path.exists():
        try:
            started_at = float(json.loads(meta_path.read_text())['started_at'])
        except Exception:
            started_at = time.time()
    else:
        started_at = time.time()
    meta_path.write_text(json.dumps({'started_at': started_at, 'stages': args.stages,
                                     'total': args.total, 'base_url': args.base_url,
                                     'task_timeout': args.task_timeout}))

    models = load_models()
    if args.only_models:
        allow = {x.strip() for x in args.only_models.split(',') if x.strip()}
        models = [m for m in models if m[0] in allow]
        if not models:
            sys.exit('--only-models 无匹配模型')
    print(f'已加载 {len(models)} 个模型样例', flush=True)
    print(f'恢复状态: 已完成 {len(existing)} 条, 在途恢复 {len(in_flight)} 条, '
          f'tail 恢复 {len(tail_tasks)} 条', flush=True)

    all_recs = list(existing) + list(in_flight.values())
    submit_fail = Counter(r.get('submit_err') or 'unknown' for r in all_recs if not r.get('submit_ok'))
    n_written = len(existing)
    sent = len(existing) + len(in_flight)

    stop = [False]

    def on_sig(signum, frame):
        if not stop[0]:
            print(f'收到信号 {signum}，优雅退出…', flush=True)
        stop[0] = True

    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)

    client = httpx.Client(base_url=args.base_url,
                          headers={'Authorization': f'Bearer {token}'},
                          timeout=httpx.Timeout(120, connect=20),
                          limits=httpx.Limits(max_connections=256, max_keepalive_connections=64))

    def write_rec(rec):
        nonlocal n_written
        with open(result_path, 'a') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        n_written += 1

    def save_journal():
        tmp = journal_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(list(in_flight.values()), ensure_ascii=False))
        os.replace(tmp, journal_path)

    def save_tail():
        tmp = tail_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(list(tail_tasks.values()), ensure_ascii=False))
        os.replace(tmp, tail_path)

    submit_pool = ThreadPoolExecutor(max_workers=args.submit_workers)
    poll_pool = ThreadPoolExecutor(max_workers=args.poll_workers)
    pending_sub = {}
    pending_poll = {}
    pending_tail = {}

    def collect_submissions():
        for fut in [f for f in pending_sub if f.done()]:
            model, ts = pending_sub.pop(fut)
            try:
                res = fut.result()
            except Exception as e:
                res = dict(ok=False, task_id=None, submit_err='exception',
                           submit_msg=str(e)[:200], submit_latency_s=None,
                           attempts=[], first_attempt_ok=False, retries_used=0)
            rec = {'round': 'r2', 'ts': ts, 'model': model, 'submitted_at': ts,
                   'submit_ok': res['ok'], 'submit_err': res.get('submit_err'),
                   'submit_msg': res.get('submit_msg'), 'task_id': res.get('task_id'),
                   'submit_latency_s': res.get('submit_latency_s'),
                   'attempts': res.get('attempts', []),
                   'first_attempt_ok': res.get('first_attempt_ok', False),
                   'retries_used': res.get('retries_used', 0),
                   'upload_id': res.get('upload_id')}
            if res['ok'] and res.get('task_id'):
                rec['status'] = 'queued'
                in_flight[res['task_id']] = rec
                save_journal()
            else:
                err = res.get('submit_err') or 'unknown'
                submit_fail[err] += 1
                rec['submit_err'] = err
                rec['final'] = True
                rec['final_status'] = 'submit_failed'
                rec['finished_at'] = time.time()
                write_rec(rec)
                if res.get('retries_used', 0) > 0:
                    print(f'[submit_fail] {time.strftime("%H:%M:%S")} {model} {err} '
                          f'(attempts={len(res.get("attempts", []))}) '
                          f'{str(res.get("submit_msg"))[:120]}', flush=True)
                else:
                    print(f'[submit_fail] {time.strftime("%H:%M:%S")} {model} {err} '
                          f'{str(res.get("submit_msg"))[:120]}', flush=True)

    print(f'开始压测 R2：total={args.total} stages={args.stages} '
          f'task_timeout={args.task_timeout}s base={args.base_url}', flush=True)
    last_print = 0.0
    last_save = time.time()
    last_report = time.time()
    last_progress = 0.0
    last_tail_sweep = 0.0
    main_done_at = None

    while not stop[0]:
        now = time.time()
        collect_submissions()

        # collect polls
        for fut in [f for f in pending_poll if f.done()]:
            tid = pending_poll.pop(fut)
            rec = in_flight.get(tid)
            if rec is None:
                continue
            rec['last_poll'] = time.time()
            try:
                res = fut.result()
            except Exception as e:
                res = {'error': str(e)[:150]}
            if 'error' in res:
                rec['poll_errors'] = rec.get('poll_errors', 0) + 1
            else:
                st = res.get('status')
                rec['last_status'] = st
                if st not in ('queued', None) and not rec.get('first_running_at'):
                    rec['first_running_at'] = time.time()
                if st in TERMINAL_STATUSES:
                    rec['final_status'] = st
                    rec['finished_at'] = time.time()
                    rec['error_code'] = res.get('error_code')
                    rec['error_msg'] = res.get('error_msg', '')
                    if res.get('batch'):
                        rec['batch'] = res['batch']
                    rec['final'] = True
                    in_flight.pop(tid, None)
                    write_rec(rec)
                    save_journal()

        # timeout -> move to tail tracking
        now = time.time()
        for tid in list(in_flight):
            rec = in_flight[tid]
            if now - rec['submitted_at'] > args.task_timeout:
                rec['final_status'] = 'poll_timeout'
                rec['finished_at'] = now
                rec['error_msg'] = (f'task timeout after {int(now - rec["submitted_at"])}s, '
                                    f'last_status={rec.get("last_status")}')
                rec['final'] = True
                t = {'task_id': tid, 'model': rec['model'],
                     'submitted_at': rec['submitted_at'], 'timeout_at': now,
                     'first_running_at': rec.get('first_running_at')}
                tail_tasks[tid] = t
                save_tail()
                in_flight.pop(tid, None)
                write_rec(rec)
                save_journal()
                print(f'[task_timeout->tail] {time.strftime("%H:%M:%S")} {rec["model"]} {tid}', flush=True)

        # dispatch polls for in_flight
        polling_tids = set(pending_poll.values())
        for tid, rec in in_flight.items():
            if tid in polling_tids:
                continue
            if now - rec.get('last_poll', 0) >= args.interval:
                fut = poll_pool.submit(poll_one, client, rec['model'], tid)
                pending_poll[fut] = tid

        # tail tracking sweeps every 60s
        if tail_tasks and now - last_tail_sweep >= 60:
            last_tail_sweep = now
            tail_polling = set(pending_tail.values())
            room = max(0, 32 - len(pending_tail))
            for tid, t in tail_tasks.items():
                if room <= 0:
                    break
                if tid in tail_polling:
                    continue
                fut = poll_pool.submit(poll_one, client, t['model'], tid)
                pending_tail[fut] = tid
                room -= 1
        if pending_tail:
            for fut in [f for f in pending_tail if f.done()]:
                tid = pending_tail.pop(fut)
                t = tail_tasks.get(tid)
                if not t:
                    continue
                try:
                    res = fut.result()
                except Exception as e:
                    res = {'error': str(e)[:150]}
                if 'error' in res:
                    t['tail_poll_errors'] = t.get('tail_poll_errors', 0) + 1
                    continue
                st = res.get('status')
                t['last_status'] = st
                if st in TERMINAL_STATUSES:
                    t['late_status'] = st
                    t['finished_at'] = time.time()
                    t['error_code'] = res.get('error_code')
                    t['error_msg'] = (res.get('error_msg') or '')[:250]
                    t['late_latency_s'] = round(t['finished_at'] - t['submitted_at'], 1)
                    with open(tail_results_path, 'a') as f:
                        f.write(json.dumps({**t, 'checked_at': time.time()},
                                           ensure_ascii=False) + '\n')
                    tail_tasks.pop(tid, None)
                    save_tail()

        # main done?
        main_running = (sent < args.total) or in_flight or pending_sub or pending_poll
        if not main_running and main_done_at is None:
            main_done_at = time.time()
            print(f'[main_done] {time.strftime("%H:%M:%S")} sent={sent} written={n_written} '
                  f'tail_pending={len(tail_tasks)}', flush=True)
            # run final report once
            try:
                import r2_stats
                r2_stats.generate_final(report_dir=report_dir)
            except Exception as e:
                print('final report err', e, flush=True)

        if main_running:
            # dispatch submissions
            elapsed = now - started_at
            si, target = current_stage(stages, elapsed)
            target = min(target, args.max_concurrency)
            active = len(in_flight) + len(pending_sub)
            while (not stop[0] and sent < args.total and active < target
                   and len(pending_sub) < args.submit_workers):
                model, params, zb = random.choice(models)
                ts = time.time()
                sent += 1
                active += 1
                fut = submit_pool.submit(submit_one, client, model, params, zb,
                                         args.upload_retries, args.task_retries,
                                         args.backoff_base)
                pending_sub[fut] = (model, ts)
        else:
            # tail tracking only; exit when tail empty or tail deadline (started+16h)
            if not tail_tasks and not pending_tail:
                break
            if time.time() - started_at > 16 * 3600:
                print('[tail_deadline] 退出 tail 跟踪', flush=True)
                break

        if now - last_print >= 30:
            last_print = now
            el = now - started_at
            si, target = current_stage(stages, el)
            print(f'[progress] conc={target} sent={sent}/{args.total} '
                  f'in_flight={len(in_flight)} pending_sub={len(pending_sub)} '
                  f'write={n_written} tail={len(tail_tasks)} '
                  f'submit_fail={sum(submit_fail.values())} '
                  f'elapsed={el/60:.1f}min', flush=True)

        if now - last_progress >= 15:
            last_progress = now
            el = now - started_at
            si, target = current_stage(stages, el)
            try:
                progress_path.write_text(json.dumps({
                    'phase': 'tail_tracking' if not main_running else 'running',
                    'stage_index': si, 'stage_conc': target, 'sent': sent,
                    'total': args.total, 'in_flight': len(in_flight),
                    'pending_sub': len(pending_sub), 'written': n_written,
                    'tail_pending': len(tail_tasks),
                    'submit_fail': sum(submit_fail.values()),
                    'started_at': started_at, 'updated_at': time.time(),
                }, ensure_ascii=False))
            except Exception:
                pass

        if now - last_report >= args.report_interval and not args.smoke:
            last_report = now
            try:
                import r2_stats
                r2_stats.write_stage_report(report_dir=report_dir)
            except Exception as e:
                print('[stage_report_error]', repr(e), flush=True)

        if now - last_save >= 15:
            save_journal()
            if tail_tasks:
                save_tail()
            last_save = now

        time.sleep(0.3)

    if pending_sub:
        cf_wait(list(pending_sub), timeout=90)
        collect_submissions()
    save_journal()
    if tail_tasks:
        save_tail()
    try:
        progress_path.write_text(json.dumps({
            'phase': 'stopped', 'sent': sent, 'total': args.total,
            'in_flight': len(in_flight), 'written': n_written,
            'tail_pending': len(tail_tasks), 'updated_at': time.time()}, ensure_ascii=False))
    except Exception:
        pass
    print(f'\n压测结束：sent={sent} written={n_written} '
          f'submit_fail={sum(submit_fail.values())} remaining_in_flight={len(in_flight)} '
          f'tail_pending={len(tail_tasks)}', flush=True)
    print('提交失败类型分布:', json.dumps(dict(submit_fail), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
