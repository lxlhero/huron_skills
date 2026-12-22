#!/usr/bin/env python3
"""墨契 Hub 生产环境大规模压测驱动器 v2。

相比 v1（stress_prod.py）的改进：
- 多线程提交，真正打满 --max-concurrency（在途任务，含上传中）
- 在途任务并行轮询
- 单任务卡死超时（--task-timeout 秒）→ poll_timeout，避免收尾永久挂起
- 在途日志（<result>.inflight.json）+ --resume 断点续跑（崩溃/重启不重发）
- 记录 submit_latency_s（upload+submit 耗时）
- 优雅退出（SIGTERM/SIGINT 保存在途日志）

用法：
  python3 stress_prod_v2.py --total 10000 --max-concurrency 50 \
      --resume --result prod-stress.jsonl
"""
import argparse, io, json, os, random, re, signal, sys, time, zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from pathlib import Path
import httpx

BASE = "https://moqi.intern-ai.org.cn"
TERMINAL_STATUSES = ('succeeded', 'failed', 'canceled', 'cancelled',
                     'partial_failed', 'partial_success')

# ---- 样例来源 ----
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
    # 2026-12-21 二次修复复测通过后新增（压测池 60 -> 62）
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
        sys.exit('缺少 HUB_TOKEN（环境变量或 ~/.hermes/secrets/moqi_hub_token）')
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


def submit_one(client, model, params, zip_bytes):
    """submit 一个任务，返回 dict(ok, task_id, err_type, err_msg, submit_latency_s)."""
    t0 = time.time()
    try:
        r = client.post(f'/hub/v2/models/{model}/uploads',
                        files=[('directory', ('samples.zip', zip_bytes, 'application/zip'))])
        if r.status_code != 201:
            return dict(ok=False, task_id=None, err_type=f'upload_http_{r.status_code}',
                        err_msg=r.text[:200], submit_latency_s=round(time.time() - t0, 3))
        up = r.json()
        body = {'upload_id': up['upload_id'], 'parameters': params}
        r2 = client.post(f'/hub/v2/models/{model}/tasks', json=body,
                         headers={'Idempotency-Key':
                                  f'stress-{model}-{int(time.time()*1000)}-{random.randint(0, 999999)}'})
        if r2.status_code != 202:
            return dict(ok=False, task_id=None, err_type=f'submit_http_{r2.status_code}',
                        err_msg=r2.text[:200], submit_latency_s=round(time.time() - t0, 3))
        return dict(ok=True, task_id=r2.json().get('task_id'), err_type=None, err_msg=None,
                    submit_latency_s=round(time.time() - t0, 3))
    except httpx.TimeoutException:
        return dict(ok=False, task_id=None, err_type='timeout', err_msg='submit timeout',
                    submit_latency_s=round(time.time() - t0, 3))
    except Exception as e:
        return dict(ok=False, task_id=None, err_type='exception', err_msg=str(e)[:200],
                    submit_latency_s=round(time.time() - t0, 3))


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
        return {'error': str(e)[:120]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--total', type=int, default=10000)
    ap.add_argument('--max-concurrency', type=int, default=50)
    ap.add_argument('--interval', type=float, default=2.0, help='同一任务两次轮询的最小间隔（秒）')
    ap.add_argument('--task-timeout', type=float, default=1800.0, help='单任务从提交到终态的最长等待（秒）')
    ap.add_argument('--ramp-seconds', type=float, default=240.0, help='并发从 10 爬升到上限的秒数（0=立即打满）')
    ap.add_argument('--submit-workers', type=int, default=12)
    ap.add_argument('--poll-workers', type=int, default=48)
    ap.add_argument('--result', default='prod-stress.jsonl')
    ap.add_argument('--resume', action='store_true')
    args = ap.parse_args()

    token = get_token()
    result_path = Path(args.result)
    journal_path = result_path.with_suffix('.inflight.json')

    existing = []
    if result_path.exists() and result_path.stat().st_size > 0:
        if not args.resume:
            sys.exit(f'{result_path} 已存在；加 --resume 续跑，或先删除后再启动')
        with open(result_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        existing.append(json.loads(line))
                    except Exception:
                        pass
    elif not args.resume:
        # fresh run: clean journal from any previous attempt
        if journal_path.exists():
            journal_path.unlink()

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

    models = load_models()
    print(f'已加载 {len(models)} 个模型样例', flush=True)
    print(f'恢复状态: 已完成 {len(existing)} 条, 在途恢复 {len(in_flight)} 条', flush=True)

    submitted_ok = sum(1 for r in existing if r.get('submit_ok')) + len(in_flight)
    submit_fail = Counter(r.get('submit_err') or 'unknown' for r in existing if not r.get('submit_ok'))
    n_written = len(existing)
    sent = len(existing) + len(in_flight)

    stop = [False]

    def on_sig(signum, frame):
        if not stop[0]:
            print(f'收到信号 {signum}，优雅退出…', flush=True)
        stop[0] = True

    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)

    client = httpx.Client(base_url=BASE, headers={'Authorization': f'Bearer {token}'},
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

    submit_pool = ThreadPoolExecutor(max_workers=args.submit_workers)
    poll_pool = ThreadPoolExecutor(max_workers=args.poll_workers)
    pending_sub = {}   # future -> (model, ts)
    pending_poll = {}  # future -> tid

    def collect_submissions():
        nonlocal submitted_ok
        for fut in [f for f in pending_sub if f.done()]:
            model, ts = pending_sub.pop(fut)
            try:
                res = fut.result()
            except Exception as e:
                res = dict(ok=False, task_id=None, err_type='exception', err_msg=str(e)[:200],
                           submit_latency_s=None)
            rec = {'ts': ts, 'model': model, 'submit_ok': res['ok'],
                   'submit_err': res.get('err_type'), 'submit_msg': res.get('err_msg'),
                   'task_id': res.get('task_id'), 'submitted_at': ts,
                   'submit_latency_s': res.get('submit_latency_s')}
            if res['ok'] and res.get('task_id'):
                submitted_ok += 1
                rec['status'] = 'queued'
                in_flight[res['task_id']] = rec
                save_journal()
            else:
                err = res.get('err_type') or 'unknown'
                submit_fail[err] += 1
                rec['submit_err'] = err
                rec['final'] = True
                rec['final_status'] = 'submit_failed'
                write_rec(rec)
                print(f'[submit_fail] {time.strftime("%H:%M:%S")} {model} {err} '
                      f'{str(res.get("err_msg"))[:120]}', flush=True)

    print(f'开始压测 v2：total={args.total} max_concurrency={args.max_concurrency} '
          f'task_timeout={args.task_timeout}s ramp={args.ramp_seconds}s', flush=True)
    t_start = time.time()
    last_print = 0.0
    last_save = time.time()

    while not stop[0] and (sent < args.total or in_flight or pending_sub or pending_poll):
        now = time.time()
        collect_submissions()

        # collect finished polls
        for fut in [f for f in pending_poll if f.done()]:
            tid = pending_poll.pop(fut)
            rec = in_flight.get(tid)
            if rec is None:
                continue
            rec['last_poll'] = time.time()
            try:
                res = fut.result()
            except Exception as e:
                res = {'error': str(e)[:120]}
            if 'error' in res:
                rec['poll_errors'] = rec.get('poll_errors', 0) + 1
            else:
                rec['last_status'] = res.get('status')
                if res.get('status') in TERMINAL_STATUSES:
                    rec['final_status'] = res['status']
                    rec['finished_at'] = time.time()
                    rec['error_code'] = res.get('error_code')
                    rec['error_msg'] = res.get('error_msg', '')
                    if res.get('batch'):
                        rec['batch'] = res['batch']
                    rec['final'] = True
                    in_flight.pop(tid, None)
                    write_rec(rec)
                    save_journal()

        # stuck task timeout
        now = time.time()
        polling_tids = set(pending_poll.values())
        for tid in list(in_flight):
            rec = in_flight[tid]
            if now - rec['submitted_at'] > args.task_timeout:
                rec['final_status'] = 'poll_timeout'
                rec['finished_at'] = now
                rec['error_msg'] = (f'task timeout after {int(now - rec["submitted_at"])}s, '
                                    f'last_status={rec.get("last_status")}')
                rec['final'] = True
                in_flight.pop(tid, None)
                write_rec(rec)
                save_journal()
                print(f'[task_timeout] {time.strftime("%H:%M:%S")} {rec["model"]} {tid}', flush=True)

        # dispatch polls
        polling_tids = set(pending_poll.values())
        for tid, rec in in_flight.items():
            if tid in polling_tids:
                continue
            if now - rec.get('last_poll', 0) >= args.interval:
                fut = poll_pool.submit(poll_one, client, rec['model'], tid)
                pending_poll[fut] = tid

        # dispatch submissions
        elapsed = now - t_start
        if args.ramp_seconds > 0 and elapsed < args.ramp_seconds:
            target = max(10, int(args.max_concurrency * elapsed / args.ramp_seconds))
        else:
            target = args.max_concurrency
        active = len(in_flight) + len(pending_sub)
        while (not stop[0] and sent < args.total and active < target
               and len(pending_sub) < args.submit_workers):
            model, params, zb = random.choice(models)
            ts = time.time()
            sent += 1
            active += 1
            fut = submit_pool.submit(submit_one, client, model, params, zb)
            pending_sub[fut] = (model, ts)

        if now - last_print >= 30:
            last_print = now
            el = now - t_start
            rate = (n_written / (el / 60)) if el > 0 else 0
            print(f'[progress] sent={sent}/{args.total} in_flight={len(in_flight)} '
                  f'pending_sub={len(pending_sub)} submit_ok={submitted_ok} '
                  f'submit_fail={sum(submit_fail.values())} written={n_written} '
                  f'rate={rate:.1f}/min elapsed={el/60:.1f}min', flush=True)

        if now - last_save >= 15:
            save_journal()
            last_save = now

        time.sleep(0.3)

    # graceful shutdown: give pending submissions up to 60s to resolve so their task_id lands in journal
    if pending_sub:
        print(f'等待 {len(pending_sub)} 个在途提交完成…', flush=True)
        cf_wait(list(pending_sub), timeout=60)
        collect_submissions()
    save_journal()
    print(f'\n压测结束：sent={sent} submitted_ok={submitted_ok} '
          f'submit_fail={sum(submit_fail.values())} written={n_written} '
          f'remaining_in_flight={len(in_flight)}', flush=True)
    print('提交失败类型分布:', json.dumps(dict(submit_fail), ensure_ascii=False), flush=True)
    print(f'结果写入 {result_path}', flush=True)


if __name__ == '__main__':
    main()
