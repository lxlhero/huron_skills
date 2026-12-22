#!/usr/bin/env python3
"""第二轮压测 watchdog：先等历史积压消化，再启动/守护 R2 压测，结束后出报告。"""
import json, os, signal, subprocess, sys, time
from pathlib import Path

BASE = Path('/Users/huron/Downloads/Hub-V6-1219')
PY = '/Users/huron/anaconda3/bin/python3'
RESULT = BASE / 'prod-stress-r2.jsonl'
JOURNAL = BASE / 'prod-stress-r2.inflight.json'
TAIL = BASE / 'prod-stress-r2.tail.json'
PROGRESS = BASE / 'stress_r2_progress.json'
STATE = BASE / 'stress_r2_watchdog.json'
LOG = BASE / 'stress_prod_r2.log'
CTX = BASE / 'round2-start-context.json'
R1_RECHECK = BASE / 'round1-recheck.json'
REPORT_DIR = BASE / 'round2_reports'

TOTAL = 10000
MAX_CONC = 200
TASK_TIMEOUT = 10800
STAGES = '50:900,100:900,150:900,200:0'
DRAIN_THRESHOLD = 30          # MQ 总积压 <= 30 视为充分消化
MAX_DRAIN_SECONDS = 7200      # 最多等待 2 小时
STALL_SECONDS = 15 * 60
MAX_RESTARTS = 20
CHECK_INTERVAL = 20


def read_token():
    tok = os.environ.get('HUB_TOKEN')
    if not tok:
        p = Path.home() / '.hermes' / 'secrets' / 'moqi_hub_token'
        tok = p.read_text().strip() if p.exists() else ''
    if not tok:
        sys.exit('watchdog_r2: 找不到 HUB_TOKEN')
    return tok


def count_lines():
    try:
        with open(RESULT, 'rb') as f:
            return sum(1 for _ in f)
    except FileNotFoundError:
        return 0


def count_journal():
    try:
        return len(json.loads(JOURNAL.read_text()))
    except Exception:
        return 0


def count_tail():
    try:
        return len(json.loads(TAIL.read_text()))
    except Exception:
        return 0


def mtime_of(p):
    try:
        return p.stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def load_progress():
    try:
        return json.loads(PROGRESS.read_text())
    except Exception:
        return {}


def write_state(**kw):
    kw['updated_at'] = time.time()
    kw['updated_str'] = time.strftime('%Y-%m-%d %H:%M:%S')
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(kw, ensure_ascii=False, indent=2))
    os.replace(tmp, STATE)


def run_mq():
    try:
        sys.path.insert(0, str(BASE))
        import mq_backlog
        return mq_backlog.fetch()
    except Exception as e:
        return {'total': None, 'queues': {}, 'error': str(e), 'ts': time.time()}


def run_recheck():
    try:
        r = subprocess.run([PY, 'round1_recheck.py'], cwd=str(BASE),
                           capture_output=True, text=True, timeout=180)
        if r.returncode == 0:
            return json.loads(R1_RECHECK.read_text())
    except Exception as e:
        print('[watchdog] recheck failed:', e, flush=True)
    return {}


class Runner:
    def __init__(self, token):
        self.token = token
        self.proc = None
        self.log_f = None
        self.restarts = 0

    def start(self):
        env = dict(os.environ)
        env['HUB_TOKEN'] = self.token
        self.log_f = open(LOG, 'ab')
        cmd = [PY, 'stress_prod_r2.py', '--total', str(TOTAL),
               '--max-concurrency', str(MAX_CONC), '--stages', STAGES,
               '--task-timeout', str(TASK_TIMEOUT),
               '--resume', '--result', 'prod-stress-r2.jsonl',
               '--report-dir', str(REPORT_DIR)]
        self.proc = subprocess.Popen(cmd, cwd=str(BASE), stdout=self.log_f,
                                     stderr=subprocess.STDOUT, env=env,
                                     start_new_session=True)
        with open(LOG, 'ab') as f:
            f.write(f'\n=== [watchdog_r2] {time.strftime("%Y-%m-%d %H:%M:%S")} '
                    f'启动 pid={self.proc.pid} restarts={self.restarts} ===\n'.encode())
        print(f'[watchdog_r2] started pid={self.proc.pid} restarts={self.restarts}', flush=True)

    def stop(self, wait=30):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=wait)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                except Exception:
                    pass
        if self.log_f:
            try:
                self.log_f.close()
            except Exception:
                pass


def run_final():
    try:
        r = subprocess.run([PY, 'r2_stats.py', '--final'], cwd=str(BASE),
                           capture_output=True, text=True, timeout=300)
        out = r.stdout.strip().splitlines()
        return out[-1] if out else f'rc={r.returncode}'
    except Exception as e:
        return f'error {e}'


def main():
    # 防止 Mac 夜间休眠
    try:
        caf = subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        caf = None

    token = read_token()
    drain_start = time.time()
    mq0 = run_mq()
    recheck = run_recheck()
    last_recheck = time.time()
    last_mq = time.time()
    mq_hist = [{'ts': mq0.get('ts'), 'total': mq0.get('total')}]

    write_state(phase='draining', mq_total=mq0.get('total'),
                mq_error=mq0.get('error'),
                round1_outstanding=recheck.get('outstanding'),
                drain_elapsed_s=0, drain_threshold=DRAIN_THRESHOLD,
                max_drain_seconds=MAX_DRAIN_SECONDS)

    # ---- 阶段 1：等待历史积压消化 ----
    while True:
        time.sleep(60)
        elapsed = time.time() - drain_start
        if time.time() - last_mq >= 60:
            last_mq = time.time()
            mq = run_mq()
            mq_hist.append({'ts': mq.get('ts'), 'total': mq.get('total')})
        if time.time() - last_recheck >= 300:
            last_recheck = time.time()
            recheck = run_recheck()
        mq_total = mq_hist[-1]['total']
        out = recheck.get('outstanding')
        write_state(phase='draining', mq_total=mq_total,
                    mq_error=mq.get('error'),
                    round1_outstanding=out,
                    round1_status_counts=recheck.get('status_counts'),
                    drain_elapsed_s=round(elapsed, 1),
                    mq_history=mq_hist[-20:])
        print(f'[watchdog_r2] drain elapsed={elapsed:.0f}s mq_total={mq_total} '
              f'round1_outstanding={out}', flush=True)
        mq_ok = isinstance(mq_total, int)
        if (mq_ok and mq_total <= DRAIN_THRESHOLD) or elapsed >= MAX_DRAIN_SECONDS:
            break

    # ---- 写开始上下文 ----
    ctx = {
        'base_url': 'https://moqi.intern-ai.org.cn',
        'drain_started_at': drain_start, 'drain_finished_at': time.time(),
        'mq_before_drain': mq0.get('total'),
        'mq_at_start': mq_hist[-1]['total'],
        'mq_history': mq_hist,
        'round1_outstanding_at_start': recheck.get('outstanding'),
        'round1_status_counts_at_start': recheck.get('status_counts'),
        'stages': STAGES, 'task_timeout': TASK_TIMEOUT, 'max_concurrency': MAX_CONC,
    }
    CTX.write_text(json.dumps(ctx, ensure_ascii=False, indent=2))
    print(f'[watchdog_r2] 积压消化阶段结束 mq={ctx["mq_at_start"]} '
          f'round1_outstanding={ctx["round1_outstanding_at_start"]}，启动 R2 压测', flush=True)

    # ---- 阶段 2：守护 R2 压测 ----
    runner = Runner(token)
    runner.start()
    last_lines = count_lines()
    last_jm = mtime_of(JOURNAL)
    last_tm = mtime_of(TAIL)
    last_progress = time.time()
    last_final = 0.0
    last_mq = time.time()
    final_rc = None

    def on_term(signum, frame):
        print('[watchdog_r2] 收到终止信号，退出（子进程保留运行）', flush=True)
        write_state(phase='watchdog_exit', lines=count_lines(), restarts=runner.restarts)
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    state = 'running'
    while True:
        time.sleep(CHECK_INTERVAL)
        lines = count_lines()
        jc = count_journal()
        tc = count_tail()
        prog = load_progress()
        phase = prog.get('phase', 'running')
        jm = mtime_of(JOURNAL)
        tm = mtime_of(TAIL)
        alive = runner.proc.poll() is None

        if lines != last_lines or jm != last_jm or tm != last_tm:
            last_lines, last_jm, last_tm = lines, jm, tm
            last_progress = time.time()

        mq_total = None
        if time.time() - last_mq >= 300:
            last_mq = time.time()
            m = run_mq()
            mq_total = m.get('total')
            mq_hist.append({'ts': m.get('ts'), 'total': mq_total})

        main_complete = lines >= TOTAL and jc == 0
        # 主循环完成（可能仍在 tail 跟踪）
        if main_complete and (phase == 'tail_tracking' or (not alive and tc >= 0)):
            state = 'tail_tracking' if alive else 'done'
            if time.time() - last_final >= 900:
                last_final = time.time()
                rp = run_final()
                write_state(phase=state, lines=lines, in_flight=jc, tail_pending=tc,
                            restarts=runner.restarts, report=rp,
                            max_concurrency=MAX_CONC, stages=STAGES,
                            task_timeout=TASK_TIMEOUT,
                            proc_pid=(runner.proc.pid if runner.proc else None))
            if not alive:
                rp = run_final()
                write_state(phase='done', lines=lines, in_flight=jc, tail_pending=tc,
                            restarts=runner.restarts, report=rp,
                            max_concurrency=MAX_CONC, stages=STAGES,
                            task_timeout=TASK_TIMEOUT, exit_code=runner.proc.returncode)
                print('[watchdog_r2] 压测完成', rp, flush=True)
                break
            write_state(phase='tail_tracking', lines=lines, in_flight=jc, tail_pending=tc,
                        restarts=runner.restarts, max_concurrency=MAX_CONC,
                        stages=STAGES, task_timeout=TASK_TIMEOUT,
                        proc_pid=(runner.proc.pid if runner.proc else None),
                        last_progress_age_s=round(time.time() - last_progress, 1))
            continue

        # 进程退出但主循环未完成 → 续跑
        if not alive and not main_complete:
            rc = runner.proc.returncode
            runner.restarts += 1
            print(f'[watchdog_r2] 子进程退出 rc={rc} lines={lines}/{TOTAL} → 第 {runner.restarts} 次续跑', flush=True)
            if runner.restarts > MAX_RESTARTS:
                write_state(phase='failed', lines=lines, in_flight=jc, tail_pending=tc,
                            restarts=runner.restarts, reason=f'restarts>{MAX_RESTARTS}')
                break
            time.sleep(3)
            runner.start()
            last_progress = time.time()
            continue

        # 主循环停滞 → 终止续跑（tail_tracking 阶段跳过）
        if alive and phase != 'tail_tracking' and time.time() - last_progress > STALL_SECONDS:
            runner.restarts += 1
            print(f'[watchdog_r2] 进度停滞 {STALL_SECONDS}s（lines={lines}）→ 重启续跑', flush=True)
            runner.stop()
            if runner.restarts > MAX_RESTARTS:
                write_state(phase='failed', lines=lines, restarts=runner.restarts, reason='stalled')
                break
            runner.start()
            last_progress = time.time()
            continue

        write_state(phase=phase if phase != 'stopped' else 'running', lines=lines,
                    in_flight=jc, tail_pending=tc, restarts=runner.restarts,
                    stage_conc=prog.get('stage_conc'),
                    sent=prog.get('sent'), submit_fail=prog.get('submit_fail'),
                    mq_total=mq_total if mq_total is not None else (mq_hist[-1]['total'] if mq_hist else None),
                    max_concurrency=MAX_CONC, stages=STAGES,
                    task_timeout=TASK_TIMEOUT,
                    proc_pid=(runner.proc.pid if runner.proc else None),
                    last_progress_age_s=round(time.time() - last_progress, 1))

    if caf:
        try:
            caf.terminate()
        except Exception:
            pass
    print(f'[watchdog_r2] 结束 state={state}', flush=True)


if __name__ == '__main__':
    main()
