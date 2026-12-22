#!/usr/bin/env python3
"""回查第一轮压测超时/在途任务的最新状态，并输出积压统计。"""
import json, os, sys, time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import httpx

BASE = 'https://moqi.intern-ai.org.cn'
TOKEN = (os.environ.get('HUB_TOKEN') or
         (Path.home() / '.hermes/secrets/moqi_hub_token').read_text().strip())
R1_RESULT = Path('/Users/huron/Downloads/Hub-V6-1219/prod-stress.jsonl')
R1_JOURNAL = Path('/Users/huron/Downloads/Hub-V6-1219/prod-stress.inflight.json')
OUT_JSON = Path('/Users/huron/Downloads/Hub-V6-1219/round1-recheck.json')
OUT_LATE = Path('/Users/huron/Downloads/Hub-V6-1219/round1-late-results.jsonl')


def main():
    rows = [json.loads(l) for l in open(R1_RESULT) if l.strip()]
    targets = {}
    for r in rows:
        if r.get('final_status') == 'poll_timeout' and r.get('task_id'):
            targets[r['task_id']] = {'model': r['model'], 'submitted_at': r.get('submitted_at'),
                                     'source': 'round1_timeout'}
    if R1_JOURNAL.exists():
        for r in json.loads(R1_JOURNAL.read_text()):
            tid = r.get('task_id')
            if tid and tid not in targets:
                targets[tid] = {'model': r['model'], 'submitted_at': r.get('submitted_at'),
                                'source': 'round1_inflight'}
    print(f'checking {len(targets)} round1 outstanding tasks...', flush=True)

    client = httpx.Client(base_url=BASE, headers={'Authorization': f'Bearer {TOKEN}'},
                          timeout=httpx.Timeout(30, connect=10))

    def check(item):
        tid, meta = item
        try:
            t = client.get(f"/hub/v2/models/{meta['model']}/tasks/{tid}").json()
            st = t.get('status')
            fin = t.get('finished', 0)
            suc = t.get('success', 0)
            tot = t.get('total', 0)
            rec = dict(task_id=tid, model=meta['model'], source=meta['source'],
                       status=st, finished=fin, success=suc, total=tot,
                       checked_at=time.time())
            if st in ('succeeded', 'failed', 'canceled', 'cancelled',
                      'partial_failed', 'partial_success'):
                try:
                    rr = client.get(f"/hub/v2/models/{meta['model']}/tasks/{tid}/result").json()
                    items = rr.get('results') or []
                    if items:
                        rec['error_code'] = items[0].get('error_code')
                        rec['error_msg'] = (items[0].get('message') or '')[:200]
                    rec['late_result'] = rr
                except Exception as e:
                    rec['result_error'] = str(e)[:100]
            return rec
        except Exception as e:
            return dict(task_id=tid, model=meta['model'], source=meta['source'],
                        status='query_error', error=str(e)[:120], checked_at=time.time())

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=12) as ex:
        res = list(ex.map(check, targets.items()))
    print('done in', round(time.time() - t0, 1), 's', flush=True)

    st = Counter(r['status'] for r in res)
    by_model = defaultdict(Counter)
    for r in res:
        by_model[r['model']][r['status']] += 1
    prev = {}
    if OUT_JSON.exists():
        try:
            prev = json.loads(OUT_JSON.read_text())
        except Exception:
            prev = {}
    terminal = [r for r in res if r['status'] not in ('queued', 'running', 'query_error')]
    OUT_JSON.write_text(json.dumps({
        'checked_at': time.time(), 'checked_str': time.strftime('%Y-%m-%d %H:%M:%S'),
        'total_checked': len(res), 'status_counts': dict(st),
        'outstanding': sum(1 for r in res if r['status'] in ('queued', 'running')),
        'tasks': res}, ensure_ascii=False))
    # append newly observed late terminal results (dedupe by task_id)
    seen = set()
    if OUT_LATE.exists():
        for l in open(OUT_LATE):
            try:
                seen.add(json.loads(l)['task_id'])
            except Exception:
                pass
    with open(OUT_LATE, 'a') as f:
        for r in terminal:
            if r['task_id'] in seen or r['source'] != 'round1_timeout':
                continue
            f.write(json.dumps({'task_id': r['task_id'], 'model': r['model'],
                                'status': r['status'], 'checked_at': r['checked_at'],
                                'error_code': r.get('error_code'),
                                'error_msg': r.get('error_msg')}, ensure_ascii=False) + '\n')
    print('status counts:', dict(st))
    print('outstanding (queued+running):', sum(1 for r in res if r['status'] in ('queued', 'running')))
    for m, c in sorted(by_model.items(), key=lambda kv: -sum(kv[1].values()))[:15]:
        print(f'  {m}: {dict(c)}')


if __name__ == '__main__':
    main()
