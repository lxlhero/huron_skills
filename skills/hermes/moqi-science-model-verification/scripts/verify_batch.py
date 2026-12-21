#!/usr/bin/env python3
"""墨契 Hub 科学模型正例验证脚本（NVIDIA /hub/v2, protocol v3）。

从交付包 samples/all31/manifest.json 驱动，批量提交 + 轮询 + 记录结果。

上传：POST /hub/v2/models/{model}/uploads（multipart directory=ZIP）
提交：POST /hub/v2/models/{model}/tasks（upload_id + parameters）
查询：GET /hub/v2/models/{model}/tasks/{task_id}
结果：GET /hub/v2/models/{model}/tasks/{task_id}/result

用法：
  HUB_BASE_URL=http://10.12.111.133:10019 HUB_TOKEN=... \
    python3 verify_batch.py --pkg <解压后的交付包目录> --submit
  python3 verify_batch.py --pkg <...> --poll
  python3 verify_batch.py --pkg <...> --models af3score,dssp --submit

结果写入 <pkg>/../verify-results.json（或 --out 指定）。
"""
import argparse, io, json, os, sys, time, zipfile
from pathlib import Path

import httpx

# manifest 名 -> Hub 模型 ID 映射（NVIDIA 注册名带 -nvidia 后缀）
HUB_ID = {'boltz2': 'boltz2-nvidia', 'esmfold2': 'esmfold2-nvidia'}


def make_zip(sample_dir: Path) -> io.BytesIO:
    """把 samples/all31/<model>/success/ 打包成 ZIP，内容为 <任务名>/<文件名>。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(sample_dir):
            for fn in sorted(files):
                p = Path(root) / fn
                rel = p.relative_to(sample_dir).as_posix()
                zi = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
                zi.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(zi, p.read_bytes())
    buf.seek(0)
    return buf


def do_submit(client, pkg: Path, models: list[str], out: Path):
    samples = pkg / 'samples' / 'all31'
    manifest = json.load(open(samples / 'manifest.json'))['models']
    results = {}
    for name in models:
        hid = HUB_ID.get(name, name)
        case = manifest[name]['cases'][0]
        params = case['request']['parameters']
        try:
            buf = make_zip(samples / name / 'success')
            r = client.post(f'/hub/v2/models/{hid}/uploads',
                            files=[('directory', ('samples.zip', buf, 'application/zip'))])
            if r.status_code != 201:
                raise RuntimeError(f'upload {r.status_code}: {r.text[:200]}')
            up = r.json()
            r2 = client.post(f'/hub/v2/models/{hid}/tasks',
                             json={'upload_id': up['upload_id'], 'parameters': params},
                             headers={'Idempotency-Key': f'v6-{hid}-{int(time.time() * 1000)}'})
            if r2.status_code != 202:
                raise RuntimeError(f'submit {r2.status_code}: {r2.text[:200]}')
            tid = r2.json().get('task_id')
            results[hid] = {'manifest': name, 'task_id': tid, 'status': 'queued',
                            'expected_files': case['expect'].get('result_zip_files', [])}
            print(f'[submit] {hid} -> {tid}', flush=True)
        except Exception as e:
            results[hid] = {'manifest': name, 'status': 'submit_error', 'error': str(e)}
            print(f'[submit_error] {hid}: {e}', flush=True)
        time.sleep(0.3)
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False))
    print(f'结果写入 {out}')


def do_poll(client, out: Path):
    if not out.is_file():
        raise SystemExit('先运行 --submit')
    results = json.load(open(out))
    for hid, rec in results.items():
        if rec.get('status') not in ('queued', 'running', 'poll_error') or 'task_id' not in rec:
            continue
        tid = rec['task_id']
        try:
            task = client.get(f'/hub/v2/models/{hid}/tasks/{tid}').json()
            rec['status'] = task.get('status')
            rec['message'] = task.get('message', '')
            if task.get('status') in ('succeeded', 'failed', 'partial_failure'):
                # 拉取逐项结果（含 error_code 和 output_s3_path）
                try:
                    detail = client.get(f'/hub/v2/models/{hid}/tasks/{tid}/result').json()
                    rec['result'] = detail.get('results')
                except Exception:
                    pass
            print(f"[{rec['status']}] {hid}", flush=True)
        except Exception as e:
            rec['poll_error'] = str(e)
            print(f'[poll_error] {hid}: {e}', flush=True)
        out.write_text(json.dumps(results, indent=2, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--pkg', type=Path, required=True, help='解压后的交付包目录（含 samples/all31/manifest.json）')
    ap.add_argument('--models', help='逗号分隔的 manifest 模型名（默认：manifest 全部模型）')
    ap.add_argument('--out', type=Path, help='结果文件路径（默认 <pkg> 上级目录 verify-results.json）')
    ap.add_argument('--submit', action='store_true')
    ap.add_argument('--poll', action='store_true')
    args = ap.parse_args()

    base = os.environ.get('HUB_BASE_URL', '').strip().rstrip('/')
    token = os.environ.get('HUB_TOKEN', '').strip()
    if not base or not token:
        ap.error('请设置 HUB_BASE_URL 和 HUB_TOKEN')
    manifest = json.load(open(args.pkg / 'samples' / 'all31' / 'manifest.json'))
    all_models = list(manifest['models'].keys())
    models = args.models.split(',') if args.models else all_models
    out = args.out or (args.pkg.parent / 'verify-results.json')

    with httpx.Client(base_url=base, headers={'Authorization': f'Bearer {token}'}, timeout=120) as client:
        if args.submit:
            do_submit(client, args.pkg, models, out)
        elif args.poll:
            do_poll(client, out)
        else:
            ap.error('请指定 --submit 或 --poll')


if __name__ == '__main__':
    main()
