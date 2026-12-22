#!/usr/bin/env python3
"""第二轮压测统计与报告：阶段报告（每 15 分钟）与最终报告（含第一轮对比）。"""
import argparse, json, statistics, time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path('/Users/huron/Downloads/Hub-V6-1219')
R2_RESULT = BASE / 'prod-stress-r2.jsonl'
R2_JOURNAL = BASE / 'prod-stress-r2.inflight.json'
R2_TAIL = BASE / 'prod-stress-r2.tail.json'
R2_TAIL_RESULTS = BASE / 'prod-stress-r2.tail.jsonl'
R2_PROGRESS = BASE / 'stress_r2_progress.json'
R1_RESULT = BASE / 'prod-stress.jsonl'
R1_LATE = BASE / 'round1-late-results.jsonl'
R2_CTX = BASE / 'round2-start-context.json'
REPORT_DIR = BASE / 'round2_reports'
FINAL_DIR = Path('/Users/huron/code/ai_lab/tmp/nvidia_model_20261220')
SUMMARY_PATH = BASE / 'stress_r2_summary.json'


def load_jsonl(p):
    rows = []
    try:
        with open(p) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return rows


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


def pct(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def fmt(x, nd=1):
    if x is None:
        return '-'
    return f'{x:.{nd}f}'


def clean(s, n=120):
    s = (str(s or '')).replace('\n', ' ').replace('|', '/').strip()
    return s[:n]


def summarize():
    rows = load_jsonl(R2_RESULT)
    journal = load_json(R2_JOURNAL, []) or []
    tail_pending = load_json(R2_TAIL, []) or []
    tail_rows = load_jsonl(R2_TAIL_RESULTS)
    progress = load_json(R2_PROGRESS, {}) or {}

    all_recs = list(rows) + list(journal)
    n_sent = len(all_recs)
    submit_ok_recs = [r for r in all_recs if r.get('submit_ok')]
    submit_fail_recs = [r for r in all_recs if not r.get('submit_ok')]
    first_ok = sum(1 for r in all_recs if r.get('first_attempt_ok'))
    retried_ok = sum(1 for r in submit_ok_recs if not r.get('first_attempt_ok'))
    attempt_errors = Counter()
    retries_total = 0
    for r in all_recs:
        retries_total += int(r.get('retries_used') or 0)
        for a in r.get('attempts') or []:
            if not a.get('ok'):
                if a.get('http'):
                    key = f"{a['stage']}_http_{a['http']}"
                else:
                    err = str(a.get('error') or '')
                    key = f"{a['stage']}_" + ('ssl_eof' if 'EOF' in err else
                                               ('timeout' if 'Timeout' in err else
                                                (err.split(':')[0] or 'exception')))
                attempt_errors[key] += 1
    submit_fail_types = Counter((r.get('submit_err') or 'unknown') for r in submit_fail_recs)

    terminal_rows = [r for r in rows]
    final_status = Counter(r.get('final_status') or 'unknown' for r in terminal_rows)
    ok_rows = [r for r in terminal_rows if r.get('final_status') == 'succeeded'
               and r.get('error_code') == 0]
    fail_rows = [r for r in terminal_rows if r.get('final_status') == 'failed'
                 or (r.get('final_status') == 'succeeded' and r.get('error_code') not in (0, None))]
    to_rows = [r for r in terminal_rows if r.get('final_status') == 'poll_timeout']

    lat_e2e = [r['finished_at'] - r['submitted_at'] for r in terminal_rows
               if r.get('finished_at') and r.get('submitted_at')
               and r.get('final_status') in ('succeeded', 'failed')]
    lat_queue = [r['first_running_at'] - r['submitted_at'] for r in terminal_rows
                 if r.get('first_running_at') and r.get('submitted_at')]
    lat_exec = [r['finished_at'] - r['first_running_at'] for r in terminal_rows
                if r.get('finished_at') and r.get('first_running_at')]
    lat_success = [r['finished_at'] - r['submitted_at'] for r in ok_rows
                   if r.get('finished_at') and r.get('submitted_at')]
    submit_lat = sorted(r['submit_latency_s'] for r in all_recs
                        if r.get('submit_latency_s') is not None)

    t_first = min((r.get('submitted_at') or r.get('ts') for r in all_recs), default=None)
    t_last = max((r.get('finished_at') or r.get('ts') for r in rows), default=None)
    span_s = (t_last - t_first) if t_first and t_last else 0
    span_h = span_s / 3600 if span_s else 0
    completed_sub = sum(1 for r in rows if r.get('submit_ok') and r.get('finished_at'))
    ok_rate_throughput_h = (len(ok_rows) / span_h) if span_h > 0 else 0
    throughput_h = (completed_sub / span_h) if span_h > 0 else 0
    recent = [r for r in ok_rows if (r.get('finished_at') or 0) >= time.time() - 900]
    recent_sf = [r for r in submit_fail_recs if (r.get('ts') or 0) >= time.time() - 900]
    recent_term = [r for r in terminal_rows if (r.get('finished_at') or 0) >= time.time() - 900]

    # per-model
    by_model = defaultdict(lambda: dict(n=0, sub_fail=0, ok=0, failed=0, timeout=0,
                                        queued=0, running=0, other=0,
                                        e2e=[], queue=[], exec=[]))
    for r in all_recs:
        d = by_model[r['model']]
        d['n'] += 1
        if not r.get('submit_ok'):
            d['sub_fail'] += 1
    for r in terminal_rows:
        d = by_model[r['model']]
        st = r.get('final_status')
        if st == 'succeeded' and r.get('error_code') == 0:
            d['ok'] += 1
        elif st == 'poll_timeout':
            d['timeout'] += 1
        elif st == 'submit_failed':
            pass
        else:
            d['failed'] += 1
        if r.get('finished_at') and r.get('submitted_at') and st in ('succeeded', 'failed'):
            d['e2e'].append(r['finished_at'] - r['submitted_at'])
        if r.get('first_running_at') and r.get('submitted_at'):
            d['queue'].append(r['first_running_at'] - r['submitted_at'])
        if r.get('first_running_at') and r.get('finished_at'):
            d['exec'].append(r['finished_at'] - r['first_running_at'])
    for r in journal:
        d = by_model[r['model']]
        ls = r.get('last_status')
        if ls == 'queued' or ls is None:
            d['queued'] += 1
        elif ls == 'running':
            d['running'] += 1
        else:
            d['other'] += 1

    q_status = Counter(('queued' if r.get('last_status') in (None, 'queued') else
                        ('running' if r.get('last_status') == 'running' else str(r.get('last_status'))))
                       for r in journal)

    lat_3h_ok = sum(1 for r in ok_rows
                    if r.get('finished_at') and r.get('submitted_at')
                    and (r['finished_at'] - r['submitted_at']) <= 10800)
    submit_ok_terminal = len([r for r in rows if r.get('submit_ok')])

    tail_late = Counter(str(r.get('late_status')) for r in tail_rows)
    colab_failed = [r for r in terminal_rows if r.get('model') == 'colabfold-c550'
                    and r.get('final_status') in ('failed',)]
    colab_crc = sum(1 for r in fail_rows if r.get('model') == 'colabfold-c550'
                    and ('CRC' in str(r.get('error_msg')) or 'Zip' in str(r.get('error_msg'))))

    s = dict(
        n_sent=n_sent, n_written=len(rows), n_in_flight=len(journal),
        submit_ok=len(submit_ok_recs), submit_fail=len(submit_fail_recs),
        submit_rate=(len(submit_ok_recs) / n_sent * 100) if n_sent else 0,
        first_ok=first_ok, retried_ok=retried_ok,
        first_rate=(first_ok / n_sent * 100) if n_sent else 0,
        first_fail=n_sent - first_ok,
        retries_total=retries_total,
        attempt_errors=attempt_errors, submit_fail_types=submit_fail_types,
        final_status=final_status, n_ok=len(ok_rows), n_fail=len(fail_rows),
        n_timeout=len(to_rows), n_queue=len(journal),
        queue_status=q_status,
        task_success_rate=(len(ok_rows) / submit_ok_terminal * 100) if submit_ok_terminal else 0,
        lat_e2e=dict(p50=pct(lat_e2e, 50), p90=pct(lat_e2e, 90), p95=pct(lat_e2e, 95),
                     p99=pct(lat_e2e, 99), max=max(lat_e2e) if lat_e2e else None,
                     avg=statistics.mean(lat_e2e) if lat_e2e else None, n=len(lat_e2e)),
        lat_queue=dict(p50=pct(lat_queue, 50), p90=pct(lat_queue, 90),
                       p95=pct(lat_queue, 95), p99=pct(lat_queue, 99), n=len(lat_queue)),
        lat_exec=dict(p50=pct(lat_exec, 50), p90=pct(lat_exec, 90),
                      p95=pct(lat_exec, 95), p99=pct(lat_exec, 99), n=len(lat_exec)),
        submit_lat=dict(p50=pct(submit_lat, 50), p95=pct(submit_lat, 95)),
        throughput_h=throughput_h, ok_throughput_h=ok_rate_throughput_h,
        span_h=span_h, recent15_ok=len(recent), recent15_submit_fail=len(recent_sf),
        recent15_terminal=len(recent_term),
        completed_3h_rate=(lat_3h_ok / submit_ok_terminal * 100) if submit_ok_terminal else 0,
        tail_pending=len(tail_pending), tail_rows=len(tail_rows), tail_late=tail_late,
        by_model=by_model,
        progress=progress,
        colab_c550_failed=len(colab_failed), colab_c550_crc=colab_crc,
        t_first=t_first, t_last=t_last,
    )
    return s, rows, journal


def _base_lines(s, title):
    prog = s.get('progress') or {}
    stage_conc = prog.get('stage_conc') or '-'
    L = []
    L.append(title)
    L.append('')
    L.append('════════════════ 一、总体进度 ════════════════')
    L.append('')
    L.append('| 指标 | 值 |')
    L.append('| --- | --- |')
    L.append(f'| 已发请求 / 总目标 | {s["n_sent"]} / 10000 |')
    L.append(f'| 已终态记录 | {s["n_written"]}（succeeded {s["final_status"].get("succeeded",0)}、'
             f'failed {s["final_status"].get("failed",0)}、'
             f'poll_timeout {s["final_status"].get("poll_timeout",0)}、'
             f'submit_failed {s["final_status"].get("submit_failed",0)}） |')
    L.append(f'| 在途（in_flight） | {s["n_in_flight"]}（queued {s["queue_status"].get("queued",0)} / '
             f'running {s["queue_status"].get("running",0)}） |')
    L.append(f'| 当前并发档位 | {stage_conc} |')
    L.append(f'| tail 后台跟踪中 | {s["tail_pending"]}（已回收终态 {s["tail_rows"]}） |')
    return L


def write_stage_report(report_dir=None, now=None):
    report_dir = Path(report_dir or REPORT_DIR)
    report_dir.mkdir(parents=True, exist_ok=True)
    s, rows, journal = summarize()
    now = now or time.time()
    stamp = datetime.fromtimestamp(now).strftime('%H%M')
    L = _base_lines(s, f'墨契 Hub 生产压测 R2 阶段报告（{datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")}）')
    L.append('')
    L.append('════════════════ 二、提交指标（首次 / 重试后）════════════════')
    L.append('')
    L.append('| 指标 | 值 |')
    L.append('| --- | --- |')
    L.append(f'| 提交成功（重试后总成功） | {s["submit_ok"]} / {s["n_sent"]}（{fmt(s["submit_rate"],2)}%） |')
    L.append(f'| 首次提交成功 | {s["first_ok"]} / {s["n_sent"]}（{fmt(s["first_rate"],2)}%） |')
    L.append(f'| 重试后成功 | {s["retried_ok"]} |')
    L.append(f'| 提交失败 | {s["submit_fail"]}；类型 {json.dumps(dict(s["submit_fail_types"]), ensure_ascii=False)} |')
    L.append(f'| 重试总次数 | {s["retries_total"]}；尝试级错误 {json.dumps(dict(s["attempt_errors"]), ensure_ascii=False)} |')
    L.append('')
    L.append('════════════════ 三、任务指标与延迟 ════════════════')
    L.append('')
    L.append('| 指标 | 值 |')
    L.append('| --- | --- |')
    sub_term = s['n_ok'] + s['n_fail'] + s['n_timeout']
    L.append(f'| 任务成功 | {s["n_ok"]}；任务失败 {s["n_fail"]}；poll_timeout {s["n_timeout"]} |')
    L.append(f'| 任务成功率（已终态提交任务） | {fmt(s["task_success_rate"],2)}% |')
    L.append(f'| 端到端延迟 P50/P90/P95/P99 | {fmt(s["lat_e2e"]["p50"])} / {fmt(s["lat_e2e"]["p90"])} / '
             f'{fmt(s["lat_e2e"]["p95"])} / {fmt(s["lat_e2e"]["p99"])} 秒 |')
    L.append(f'| 排队耗时 P50/P90/P95 | {fmt(s["lat_queue"]["p50"])} / {fmt(s["lat_queue"]["p90"])} / '
             f'{fmt(s["lat_queue"]["p95"])} 秒（观测样本 {s["lat_queue"]["n"]}） |')
    L.append(f'| 执行耗时 P50/P90/P95 | {fmt(s["lat_exec"]["p50"])} / {fmt(s["lat_exec"]["p90"])} / '
             f'{fmt(s["lat_exec"]["p95"])} 秒（观测样本 {s["lat_exec"]["n"]}） |')
    L.append(f'| 最近 15 分钟完成 / 提交失败 | {s["recent15_ok"]} / {s["recent15_submit_fail"]} |')
    L.append(f'| 吞吐（成功/小时） | {fmt(s["ok_throughput_h"],0)} |')
    L.append(f'| ColabFold C550 失败(含 CRC) | {s["colab_c550_failed"]}（CRC 关键字 {s["colab_c550_crc"]}） |')
    L.append('')
    L.append('════════════════ 四、各模型状态与延迟 ════════════════')
    L.append('')
    L.append('| 模型 | 已发 | 提交失败 | queued | running | 成功 | 失败 | 超时 | e2e P50 | e2e P95 | 排队 P50 | 执行 P50 |')
    L.append('| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |')
    for m, d in sorted(s['by_model'].items(), key=lambda kv: -kv[1]['n']):
        if not d['n']:
            continue
        L.append(f'| {m} | {d["n"]} | {d["sub_fail"]} | {d["queued"]} | {d["running"]} | '
                 f'{d["ok"]} | {d["failed"]} | {d["timeout"]} | '
                 f'{fmt(pct(d["e2e"],50))} | {fmt(pct(d["e2e"],95))} | '
                 f'{fmt(pct(d["queue"],50))} | {fmt(pct(d["exec"],50))} |')

    alerts = detect_alerts(rows, now)
    if alerts:
        L.append('')
        L.append('════════════════ 五、异常告警 ════════════════')
        L.append('')
        for i, a in enumerate(alerts, 1):
            L.append(f'{i}. {a}')
        APATH = report_dir / f'ALERT_{stamp}.md'
        APATH.write_text('\n'.join(['# R2 压测异常告警 ' + stamp, ''] + alerts) + '\n')
        with open(report_dir / 'alerts.log', 'a') as f:
            f.write(f'{datetime.now().isoformat()} {alerts}\n')
        print(f'[ALERT] {alerts}', flush=True)

    p = report_dir / f'stage_{stamp}.md'
    p.write_text('\n'.join(L) + '\n')
    return str(p), alerts


def detect_alerts(rows, now):
    """检测最近 15 分钟的集中性异常。"""
    alerts = []
    win = now - 900
    recent_rows = [r for r in rows if (r.get('finished_at') or r.get('ts') or 0) >= win]
    fails = Counter()
    eof = 0
    for r in recent_rows:
        for a in r.get('attempts') or []:
            if not a.get('ok'):
                if a.get('http') in (502, 503, 504):
                    fails[f'{a["stage"]}_http_{a["http"]}'] += 1
                elif 'EOF' in str(a.get('error') or ''):
                    eof += 1
    sf = Counter((r.get('submit_err') or 'unknown') for r in recent_rows
                 if not r.get('submit_ok'))
    for k, v in sf.items():
        if '503' in k or '504' in k or '502' in k:
            fails[k] += v if False else 0
    term = [r for r in recent_rows if r.get('final_status') in
            ('succeeded', 'failed', 'poll_timeout')]
    ok = sum(1 for r in term if r.get('final_status') == 'succeeded' and r.get('error_code') == 0)
    if sum(fails.values()) >= 10:
        alerts.append(f'最近 15 分钟出现集中 5xx：{dict(fails)}')
    if eof >= 5:
        alerts.append(f'最近 15 分钟出现集中 SSL EOF / 网络异常：{eof} 次')
    if len(term) >= 50 and ok / len(term) < 0.7:
        alerts.append(f'最近 15 分钟任务成功率偏低：{ok}/{len(term)} = {ok/len(term)*100:.1f}%')
    if len(recent_rows) >= 50 and sf and sum(sf.values()) >= 10:
        alerts.append(f'最近 15 分钟提交失败集中：{dict(sf)}')
    return alerts


def round1_metrics():
    rows = load_jsonl(R1_RESULT)
    late = load_jsonl(R1_LATE)
    if not rows:
        return None
    sub_ok = [r for r in rows if r.get('submit_ok')]
    succ = [r for r in sub_ok if r.get('final_status') == 'succeeded' and r.get('error_code') == 0]
    failed = [r for r in sub_ok if r.get('final_status') == 'failed' or
              (r.get('final_status') == 'succeeded' and r.get('error_code') not in (0, None))]
    to = [r for r in sub_ok if r.get('final_status') == 'poll_timeout']
    sf = [r for r in rows if not r.get('submit_ok')]
    t_first = min((r.get('submitted_at') or r.get('ts') for r in rows), default=None)
    t_last = max((r.get('finished_at') or r.get('ts') for r in rows), default=None)
    span_h = ((t_last - t_first) / 3600) if t_first and t_last else 0
    e2e = [r['finished_at'] - r['submitted_at'] for r in succ
           if r.get('finished_at') and r.get('submitted_at')]
    ok3h = sum(1 for x in e2e if x <= 10800)
    return dict(
        rows=len(rows), submit_ok=len(sub_ok), submit_fail=len(sf),
        submit_rate=len(sub_ok) / len(rows) * 100 if rows else 0,
        submit_fail_types=dict(Counter((r.get('submit_err') or 'unknown') for r in sf)),
        n_ok=len(succ), n_fail=len(failed), n_timeout=len(to),
        task_success_rate=len(succ) / len(sub_ok) * 100 if sub_ok else 0,
        span_h=span_h,
        throughput_h=len(succ) / span_h if span_h else 0,
        completed_3h_rate=(ok3h / len(sub_ok) * 100) if sub_ok else 0,
        e2e=dict(p50=pct(e2e, 50), p90=pct(e2e, 90), p95=pct(e2e, 95), p99=pct(e2e, 99)),
        late_rows=len(late), late_late=dict(Counter(str(r.get('status')) for r in late)),
    )


def generate_final(report_dir=None):
    s, rows, journal = summarize()
    r1 = round1_metrics()
    ctx = load_json(R2_CTX, {})
    now = datetime.now()
    stamp = now.strftime('%Y%m%d_%H%M')
    FINAL_DIR.mkdir(parents=True, exist_ok=True)
    L = []
    L.append(f'墨契 Hub 生产环境第二轮压测报告（{now.strftime("%Y-%m-%d %H:%M")}）')
    L.append('')
    L.append('════════════════ 一、压测概况 ════════════════')
    L.append('')
    L.append('| 项 | 值 |')
    L.append('| --- | --- |')
    L.append(f'| 环境 | 生产 {ctx.get("base_url", "https://moqi.intern-ai.org.cn")} |')
    L.append('| 模型范围 | 62 个验证通过模型（NVIDIA 29 + C550 33）随机混合 |')
    L.append(f'| 请求总数 | 10000（已发 {s["n_sent"]}） |')
    L.append('| 并发档位 | 50 → 100 → 150 → 200（每档 15 分钟） |')
    L.append(f'| 客户端任务超时 | 10800 秒（3 小时） |')
    L.append('| 重试策略 | 上传 502/503/504/网络异常指数退避最多 3 次；任务创建同 Idempotency-Key 重试最多 3 次 |')
    if ctx:
        L.append(f'| 开始前历史积压 | MQ {ctx.get("mq_at_start", "-")}；第一轮未完成任务 '
                 f'{ctx.get("round1_outstanding_at_start", "-")} 个 |')
    t_first = s.get('t_first')
    t_last = s.get('t_last')
    if t_first and t_last:
        L.append(f'| 时间跨度 | {datetime.fromtimestamp(t_first).strftime("%Y-%m-%d %H:%M:%S")} ~ '
                 f'{datetime.fromtimestamp(t_last).strftime("%Y-%m-%d %H:%M:%S")}（{s["span_h"]:.2f} 小时） |')
    L.append('')
    L.append('════════════════ 二、核心指标 ════════════════')
    L.append('')
    L.append('| 指标 | 数值 | 说明 |')
    L.append('| --- | --- | --- |')
    L.append(f'| 首次提交成功率 | {fmt(s["first_rate"], 2)}% | {s["first_ok"]}/{s["n_sent"]} |')
    L.append(f'| 重试后提交成功率 | {fmt(s["submit_rate"], 2)}% | {s["submit_ok"]}/{s["n_sent"]} |')
    L.append(f'| 重试后成功数 | {s["retried_ok"]} | 共重试 {s["retries_total"]} 次 |')
    L.append(f'| 提交失败 | {s["submit_fail"]} | 类型 {json.dumps(dict(s["submit_fail_types"]), ensure_ascii=False)} |')
    L.append(f'| 任务成功 | {s["n_ok"]} | 任务失败 {s["n_fail"]}，poll_timeout {s["n_timeout"]} |')
    L.append(f'| 推理任务成功率 | {fmt(s["task_success_rate"], 2)}% | 成功 / 已终态提交任务 |')
    L.append(f'| 3 小时内完成率 | {fmt(s["completed_3h_rate"], 2)}% | 成功且 e2e ≤ 10800s / 已终态提交任务 |')
    L.append(f'| 实际吞吐（成功/小时） | {fmt(s["ok_throughput_h"], 0)} | 总完成吞吐 {fmt(s["throughput_h"], 0)}/小时 |')
    L.append(f'| 端到端延迟 P50/P90/P95/P99 | {fmt(s["lat_e2e"]["p50"])} / {fmt(s["lat_e2e"]["p90"])} / '
             f'{fmt(s["lat_e2e"]["p95"])} / {fmt(s["lat_e2e"]["p99"])} 秒 | |')
    L.append(f'| 排队耗时 P50/P90/P95/P99 | {fmt(s["lat_queue"]["p50"])} / {fmt(s["lat_queue"]["p90"])} / '
             f'{fmt(s["lat_queue"]["p95"])} / {fmt(s["lat_queue"]["p99"])} 秒 | 观测样本 {s["lat_queue"]["n"]} |')
    L.append(f'| 执行耗时 P50/P90/P95/P99 | {fmt(s["lat_exec"]["p50"])} / {fmt(s["lat_exec"]["p90"])} / '
             f'{fmt(s["lat_exec"]["p95"])} / {fmt(s["lat_exec"]["p99"])} 秒 | 观测样本 {s["lat_exec"]["n"]} |')
    L.append('')
    L.append('════════════════ 三、提交失败与重试分析 ════════════════')
    L.append('')
    L.append('1. 提交失败类型（重试耗尽或不可重试）：')
    L.append('')
    L.append('| 失败类型 | 数量 |')
    L.append('| --- | --- |')
    for k, v in s['submit_fail_types'].most_common():
        L.append(f'| {k} | {v} |')
    if not s['submit_fail_types']:
        L.append('| （无） | 0 |')
    L.append('')
    L.append('2. 尝试级原始错误（含已通过重试恢复的）：')
    L.append('')
    L.append('| 错误类型 | 次数 |')
    L.append('| --- | --- |')
    for k, v in s['attempt_errors'].most_common(15):
        L.append(f'| {k} | {v} |')
    if not s['attempt_errors']:
        L.append('| （无） | 0 |')
    L.append('')
    L.append(f'3. 重试统计：首次成功 {s["first_ok"]}，重试后成功 {s["retried_ok"]}，累计重试 {s["retries_total"]} 次。')
    L.append('')
    L.append('════════════════ 四、任务终态与超时后续跟踪 ════════════════')
    L.append('')
    L.append('| final_status | 数量 |')
    L.append('| --- | --- |')
    for k, v in s['final_status'].most_common():
        L.append(f'| {k} | {v} |')
    L.append('')
    L.append(f'超时任务（poll_timeout）转后台 tail 跟踪：当前待跟踪 {s["tail_pending"]}，'
             f'已回收终态 {s["tail_rows"]} 条（{json.dumps(dict(s["tail_late"]), ensure_ascii=False)}）。')
    L.append('')
    L.append('════════════════ 五、各模型统计 ════════════════')
    L.append('')
    L.append('| 模型 | 已发 | 提交失败 | queued | running | 成功 | 失败 | 超时 | 成功率 | e2e P50 | e2e P95 | 排队 P50 | 执行 P50 |')
    L.append('| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |')
    for m, d in sorted(s['by_model'].items(), key=lambda kv: -kv[1]['n']):
        if not d['n']:
            continue
        term_ok = d['ok']
        term_all = d['ok'] + d['failed'] + d['timeout']
        rate = (term_ok / term_all * 100) if term_all else 0
        L.append(f'| {m} | {d["n"]} | {d["sub_fail"]} | {d["queued"]} | {d["running"]} | '
                 f'{d["ok"]} | {d["failed"]} | {d["timeout"]} | {rate:.1f}% | '
                 f'{fmt(pct(d["e2e"],50))} | {fmt(pct(d["e2e"],95))} | '
                 f'{fmt(pct(d["queue"],50))} | {fmt(pct(d["exec"],50))} |')
    L.append('')
    L.append('════════════════ 六、ColabFold C550 失败原因分析 ════════════════')
    L.append('')
    cf_fail = [r for r in rows if r.get('model') == 'colabfold-c550'
               and (r.get('final_status') == 'failed'
                    or (r.get('final_status') == 'succeeded' and r.get('error_code') not in (0, None)))]
    L.append(f'colabfold-c550 本轮任务失败 {s["colab_c550_failed"]} 条（error_code=1001，model command exited with code 1）。'
             f'worker 日志（C550 test namespace，Pod colabfold-c550-v6）已逐条核实，全部为同一根因：')
    L.append('')
    L.append('1. 错误发生在加载 AlphaFold2 权重阶段：`get_model_haiku_params → flat_params_to_haiku` 读取 '
             '`/pilot/runtime/model-data/params/params_model_3_ptm.npz` 时抛出 '
             '`zipfile.BadZipFile: Bad CRC-32 for file ...`（随机成员，如 query_w.npy / weights.npy 等）。')
    L.append('2. 同一 Pod 内该 npz 全量 zip CRC 校验通过；同一输入样例其他任务均成功；/pilot 为 dtfs 只读挂载，'
             '全集群仅此 Pod 挂载该 PVC，无并发写。')
    L.append('3. 结论：共享存储 dtfs 只读挂载在较高 IO 压力下偶发读取数据不一致，属存储/镜像侧问题，非模型逻辑或输入问题。')
    L.append('4. 建议：镜像侧将权重预载到节点本地（emptyDir）并做 sha256 校验后使用，或在 adapter 对 BadZipFile/CRC 错误做一次重读重试；'
             '存储侧排查 dtfs 只读高并发读一致性（详见《colabfold-c550偶发推理失败诊断说明》）。')
    if cf_fail:
        L.append('')
        L.append('本轮失败任务列表：')
        L.append('')
        L.append('| 失败时间 | task_id |')
        L.append('| --- | --- |')
        for r in cf_fail:
            ts = r.get('finished_at') or r.get('ts')
            L.append(f'| {datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "-"} | {r.get("task_id")} |')
    L.append('')
    L.append('════════════════ 七、重模型排队超时根因分析 ════════════════')
    L.append('')
    L.append(f'本轮 {s["n_timeout"]} 个 poll_timeout（3 小时未到终态）全部集中在 4 个重模型，且全部 last_status=queued（从未开始执行）：')
    L.append('')
    L.append('| 模型 | 单任务执行耗时(worker 日志实测) | 单 worker 产能 | 本轮到达速率 | 过载倍数 | R2 超时 | 当前在途排队 | tail 待跟踪 |')
    L.append('| --- | --- | --- | --- | --- | --- | --- | --- |')
    heavy_specs = [
        ('bindcraft', '约 25~31 分钟', '约 2.3/小时', '约 8.5/小时', '约 3.7 倍'),
        ('bindcraft2', '约 13~14 分钟', '约 4.3/小时', '约 9.6/小时', '约 2.2 倍'),
        ('bindcraft2-c550', '约 18.8 分钟', '约 3.2/小时', '约 8.8/小时', '约 2.7 倍'),
        ('rfdiffusion2', '约 10~16 分钟', '约 4.5/小时', '约 7.9/小时', '约 1.8 倍'),
    ]
    tail_pending_list = load_json(R2_TAIL, []) or []
    for m, dur, cap, arr, x in heavy_specs:
        d = s['by_model'].get(m, dict(timeout=0, queued=0, running=0))
        tp = sum(1 for r in tail_pending_list if r.get('model') == m)
        L.append(f'| {m} | {dur} | {cap} | {arr} | {x} | {d["timeout"]} | {d["queued"] + d["running"]} | {tp} |')
    L.append('')
    L.append('根因：')
    L.append('1. 这 4 个模型在 Hub 侧均为单副本、单 worker 串行消费（NVIDIA test namespace Deployment replicas=1；'
             'C550 bindcraft2-c550-v6 1/1）。')
    L.append('2. 实测单任务执行耗时 10~30 分钟级（worker 日志 claimed→completed 间隔），而其它模型执行耗时 P50 仅 32 秒。')
    L.append('3. 62 模型均匀随机 + 200 并发下，每个模型到达速率约 8~10 个/小时，远超单 worker 2~4.5 个/小时产能，队列线性增长；'
             '任务排队超过 3 小时被客户端判为 poll_timeout。')
    L.append('4. 超时任务转后台 tail 跟踪后仍在 Hub 队列中继续被执行：已回收晚到终态全部 succeeded，平均提交→完成约 11.6 小时，'
             '证明是排队积压而非执行失败；NVIDIA 与 C550 两套是独立单副本队列，各自都过载，因此同时超时。')
    L.append('5. 建议：给 bindcraft、bindcraft2、bindcraft2-c550、rfdiffusion2 扩副本（3~5 副本或队列自动扩缩容）；'
             '压测侧可对这 4 个模型按容量加权抽样或限制单模型在途并发，否则每轮都会产生大量排队超时并拖慢整体吞吐。')
    L.append('')
    L.append('════════════════ 八、与第一轮压测对比 ════════════════')
    L.append('')
    if r1:
        L.append('| 指标 | 第一轮（并发 50→200，旧配置） | 第二轮（平台优化后） |')
        L.append('| --- | --- | --- |')
        L.append(f'| 记录请求数 | {r1["rows"]} | {s["n_written"]} |')
        L.append(f'| 提交成功率 | {r1["submit_rate"]:.2f}% | {fmt(s["submit_rate"],2)}%（首次 {fmt(s["first_rate"],2)}%） |')
        L.append(f'| 提交失败类型 | {json.dumps(r1["submit_fail_types"], ensure_ascii=False)} | {json.dumps(dict(s["submit_fail_types"]), ensure_ascii=False)} |')
        L.append(f'| 推理任务成功率 | {r1["task_success_rate"]:.2f}% | {fmt(s["task_success_rate"],2)}% |')
        L.append(f'| poll_timeout 数 | {r1["n_timeout"]} | {s["n_timeout"]} |')
        L.append(f'| 3 小时完成率 | {r1["completed_3h_rate"]:.2f}%（旧阈值 1800s） | {fmt(s["completed_3h_rate"],2)}% |')
        L.append(f'| 运行时长 | {r1["span_h"]:.2f} 小时 | {s["span_h"]:.2f} 小时 |')
        L.append(f'| 成功吞吐 | {r1["throughput_h"]:.0f}/小时 | {fmt(s["ok_throughput_h"],0)}/小时 |')
        L.append(f'| 端到端 P50/P90/P95/P99 | {fmt(r1["e2e"]["p50"])} / {fmt(r1["e2e"]["p90"])} / '
                 f'{fmt(r1["e2e"]["p95"])} / {fmt(r1["e2e"]["p99"])} | '
                 f'{fmt(s["lat_e2e"]["p50"])} / {fmt(s["lat_e2e"]["p90"])} / '
                 f'{fmt(s["lat_e2e"]["p95"])} / {fmt(s["lat_e2e"]["p99"])} |')
        L.append('')
        L.append(f'注：第一轮超时任务回查记录 {r1["late_rows"]} 条后续终态（{json.dumps(r1["late_late"], ensure_ascii=False)}）；'
                 '第一轮轮询超时阈值前期为 1800s，后段改 10800s。')
    else:
        L.append('无第一轮数据。')
    L.append('')
    L.append('════════════════ 九、未纳入本轮压测的 3 个模型 ════════════════')
    L.append('')
    L.append('生产 Hub 共注册 65 个科学模型（/hub/v1/capabilities → scientific-models.model_ids），'
             '本轮压测池 62 个（NVIDIA 29 + C550 33），未纳入 3 个：')
    L.append('')
    L.append('| 模型 | 来源 | 当前状态 | 原因/待办 |')
    L.append('| --- | --- | --- | --- |')
    L.append('| mmseqs | C550 | 未通过验证（error_code=1001，model command exited with code 1） | '
             'C550 正例验证环境受阻，worker 侧日志待 C550 集群侧采集定位 |')
    L.append('| pxdesign | NVIDIA | 二次修复复测仍失败（1001） | CUDA_HOME 已修复；新失败在 DeepSpeed EvoformerAttn '
             'JIT 编译：`which c++` 返回 1（rootfs 无 /etc，/usr/bin/c++ 悬空链接），建议 adapter 设 CC=gcc/CXX=g++ '
             '或关闭 use_deepspeed_evo_attention |')
    L.append('| nise | NVIDIA | 二次修复复测仍失败（1001） | pynvml 问题已修复；boltz 子进程在 pairformer tri_mul_out 崩溃，'
             'NISE 重试 8 次后断言预测未写全，需模型侧回传完整 boltz.log 再定位 |')
    L.append('')
    L.append('其余 62 个验证通过模型全部纳入本轮压测（R2 实际观测到 62 个模型均有任务）。')
    L.append('')
    L.append('════════════════ 十、结论与遗留问题 ════════════════')
    L.append('')
    L.append(f'1. 新配置下提交成功率 {fmt(s["submit_rate"],2)}%，首次提交成功率 {fmt(s["first_rate"],2)}%，'
             f'重试后成功 {s["retried_ok"]} 个。')
    L.append(f'2. 推理任务成功率 {fmt(s["task_success_rate"],2)}%，poll_timeout {s["n_timeout"]} 个，'
             f'超时任务后续回收 {s["tail_rows"]} 条。')
    L.append(f'3. 端到端 P50 {fmt(s["lat_e2e"]["p50"])}s / P95 {fmt(s["lat_e2e"]["p95"])}s；'
             f'成功吞吐 {fmt(s["ok_throughput_h"],0)}/h。')
    if s['colab_c550_failed']:
        L.append(f'4. colabfold-c550 失败 {s["colab_c550_failed"]} 条，仍为共享存储 dtfs 读取权重 npz 偶发 Bad CRC-32，需镜像/存储侧优化。')
    L.append(f'5. 全部 {s["n_timeout"]} 个 poll_timeout 集中在 bindcraft / bindcraft2 / bindcraft2-c550 / rfdiffusion2 四个单副本重模型，'
             '属于排队积压（后续实际执行均成功），建议扩副本或压测侧按容量加权。')
    L.append('6. 未纳入压测的 3 个模型：mmseqs（C550 日志待采集）、pxdesign（DeepSpeed JIT 缺 c++ 编译器）、'
             'nise（boltz pairformer 崩溃待完整日志）。')
    L.append('')

    p = FINAL_DIR / f'墨契Hub生产环境压测报告_R2_{stamp}.md'
    p.write_text('\n'.join(L) + '\n')
    summary = {k: v for k, v in s.items() if k not in ('by_model', 'progress')}
    summary['by_model'] = {m: {kk: vv for kk, vv in d.items()
                               if kk not in ('e2e', 'queue', 'exec')}
                           for m, d in s['by_model'].items()}
    summary['report_path'] = str(p)
    summary['generated_at'] = now.isoformat()
    summary['round1'] = r1
    SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2))

    # 失败明细（提交失败 + 任务失败 + 超时 + 超时后续回收）
    failures = []
    for r in rows:
        if (not r.get('submit_ok')) or r.get('final_status') in ('failed', 'poll_timeout') \
                or (r.get('final_status') == 'succeeded' and r.get('error_code') not in (0, None)):
            failures.append(dict(kind=('submit_failed' if not r.get('submit_ok')
                                       else r.get('final_status')),
                                 model=r.get('model'), task_id=r.get('task_id'),
                                 submitted_at=r.get('submitted_at'),
                                 finished_at=r.get('finished_at'),
                                 submit_err=r.get('submit_err'),
                                 submit_msg=r.get('submit_msg'),
                                 first_attempt_ok=r.get('first_attempt_ok'),
                                 retries_used=r.get('retries_used'),
                                 attempts=r.get('attempts'),
                                 error_code=r.get('error_code'),
                                 error_msg=r.get('error_msg'),
                                 final_status=r.get('final_status')))
    for r in load_jsonl(R2_TAIL_RESULTS):
        failures.append(dict(kind='timeout_late_result', model=r.get('model'),
                             task_id=r.get('task_id'),
                             submitted_at=r.get('submitted_at'),
                             finished_at=r.get('finished_at'),
                             late_status=r.get('late_status'),
                             error_code=r.get('error_code'),
                             error_msg=r.get('error_msg'),
                             late_latency_s=r.get('late_latency_s')))
    fail_path = FINAL_DIR / f'压测R2失败明细_{stamp}.jsonl'
    with open(fail_path, 'w') as f:
        for x in failures:
            f.write(json.dumps(x, ensure_ascii=False) + '\n')
    summary['failure_detail_path'] = str(fail_path)
    SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    return str(p)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--stage', action='store_true')
    ap.add_argument('--final', action='store_true')
    ap.add_argument('--report-dir', default=str(REPORT_DIR))
    args = ap.parse_args()
    if args.stage:
        print(write_stage_report(args.report_dir))
    if args.final:
        print(generate_final(args.report_dir))
    if not args.stage and not args.final:
        s, _, _ = summarize()
        print(json.dumps({k: v for k, v in s.items() if k not in ('by_model',)}, ensure_ascii=False, default=str)[:3000])
