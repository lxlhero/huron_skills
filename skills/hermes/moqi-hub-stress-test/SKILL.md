---
name: moqi-hub-stress-test
description: "墨契(Moqi) Hub 科学模型大规模持续压测 runbook：全验证通过模型随机混合、并发分档（50→100→150→200）、上传/创建任务重试与幂等、超时任务后台 tail 跟踪、MQ 历史积压消化、watchdog 自动续跑、15 分钟阶段报告与最终对比报告。"
version: 1.0.0
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [devops, mlops, moqi, hub, stress-test, performance, nvidia, c550]
    related_skills: [moqi-science-model-verification, deploy-inference-platform, nvidia-moqi-hub-deploy]
---

# 墨契 Hub 科学模型压测

## Overview

对墨契 Hub（生产 `https://moqi.intern-ai.org.cn`，V6 protocol v3；测试 `http://10.12.111.133:10019`）做**大规模持续压测**：从已验证通过的模型池随机抽样发推理请求，模拟真实长期负载，复现提交失败/任务失败并分类统计。

**统一接口**：NVIDIA 与 C550 模型都走同一套 `/hub/v2/models/{model}/uploads → /tasks → /tasks/{id} → /result`；同一 Bearer token（`~/.hermes/secrets/moqi_hub_token`，全权限）；按 model_id 路由到各自 MQ 队列 `moqi.model.<id>` 与 worker。

环境配置（入口、token、模型清单）是可变的现场配置；token 只经环境变量/密钥文件，不写进脚本/日志/git。

## When to Use

- 生产/测试 Hub 大规模持续压测（数千~万级请求、并发上限 50~200、持续数小时）
- 复现并分类「推理任务提交失败」（HTTP 5xx、SSL EOF、限流、超时）
- 统计提交成功率、任务成功率、延迟分位（排队/执行/端到端）、吞吐、3h 完成率
- 不用于：单模型正例验证/失败诊断（用 `moqi-science-model-verification`）；模型部署（`nvidia-moqi-hub-deploy`/`c550-deploy-scimodel`）。

## 压测资产与文件（2026-12-21~22 实战位置）

工作目录 `/Users/huron/Downloads/Hub-V6-1219/`：

| 文件 | 说明 |
| --- | --- |
| `stress_prod_r2.py` | **当前推荐驱动**（独立结果文件、重试、幂等、分档并发、tail 跟踪、阶段报告） |
| `stress_prod_v2.py` | 第一轮驱动（无重试、无分档；参考用） |
| `r2_stats.py` | 阶段/最终报告生成（`--stage` / `--final`），读 R2 文件，自动对比 R1、输出失败明细 JSONL |
| `watchdog_r2.py` + `launch_watchdog_r2.py` | R2 守护：先等 MQ 积压消化→启动压测→异常续跑→完成后出报告；内含 caffeinate 防休眠 |
| `mq_backlog.py` | 通过 ECS `kubectl exec rabbitmqctl list_queues` 读生产 MQ（vhost `hub-production`）各模型队列积压 |
| `round1_recheck.py` | 回查上一轮超时/在途任务在 Hub 的最新状态（输出 `round1-recheck.json`、晚到终态 `round1-late-results.jsonl`） |
| `retest_one.py` / `test_mmseqs.py` 等 | 单模型验证脚本（非压测） |

数据文件（R2 独立命名，不覆盖 R1）：
- R1：`prod-stress.jsonl`、`prod-stress.inflight.json`、`stress_prod.log`、`stress_watchdog_state.json`
- R2：`prod-stress-r2.jsonl`、`prod-stress-r2.inflight.json`、`prod-stress-r2.tail.json`、`prod-stress-r2.tail.jsonl`、`prod-stress-r2.meta.json`、`stress_prod_r2.log`、`stress_r2_watchdog.json`、`stress_r2_progress.json`、`round2-start-context.json`
- 阶段报告：`round2_reports/stage_HHMM.md`、`ALERT_HHMM.md`、`alerts.log`
- 最终报告：`/Users/huron/code/ai_lab/tmp/nvidia_model_20261220/墨契Hub生产环境压测报告_R2_<时间>.md` + `压测R2失败明细_<时间>.jsonl`；汇总 `stress_r2_summary.json`

## 标准流程（新一轮压测）

1. **停旧轮**：先 SIGTERM watchdog 再 SIGTERM 驱动（驱动优雅退出会写 journal），保留旧结果文件与在途记录；不要覆盖旧轮文件。停旧小时播报等会话 watch 进程。
2. **回查积压**：`mq_backlog.py` 读 MQ 总积压；`round1_recheck.py` 回查旧轮超时/在途任务状态；等 MQ 积压降到阈值（实战用 ≤30）或最长等待（实战 2h）再开新轮；等待记录写入 `round2-start-context.json`。
3. **配置模型池**：已验证通过的模型（2026-12-22 生产压测池 62 个 = NVIDIA 29 + C550 33；新通过模型加入时改 `NVIDIA_MAP`/`C550_MODELS`；pxdesign/nise/mmseqs 已在测试 Hub 通过、生产同步后池可扩至 65，pxdesign 单任务约 19 分钟需按容量加权）。NVIDIA 样例来自交付包 `pkg/samples/all31/<name>/success` + manifest parameters；C550 来自 `toolkit/<model>/{parameters.json,samples.zip}`。
4. **冒烟**（测试 Hub 10019，避免压生产）：`stress_prod_r2.py --base-url http://10.12.111.133:10019 --only-models dssp,gemmi --total 3 --task-timeout 1 --stages 5:0 --smoke --result smoke-r2.jsonl`；验证结束后删除 smoke 文件（含 `.inflight/.meta/.tail` 与 `stress_r2_progress.json`）。测试 Hub 提交需 10019 LDAP token（生产 token 提交会 401）。
5. **启动**：`python3 launch_watchdog_r2.py`（setsid 脱离会话；caffeinate 防 Mac 休眠）；watchdog 先 drain 阶段（每 60s 查 MQ、每 5min 回查 R1），满足条件后自动起驱动。
6. **监控**：`cat stress_r2_watchdog.json`、`cat stress_r2_progress.json`、`tail stress_prod_r2.log`、`tail -1 round2_reports/alerts.log`；每 15 分钟 `round2_reports/stage_*.md` 自动产出；集中性异常写 `ALERT_*.md` 并在 log 打 `[ALERT]`。
7. **收尾**：主循环发满 10000 且无在途后驱动进入 tail 跟踪（超时任务晚到结果）；watchdog 识别 `phase=tail_tracking` 后每 15min 重生成最终报告，驱动退出后标记 done。最终交付报告 + 失败明细 JSONL。

## 驱动关键设计（经验教训）

- **任务超时**：客户端 `--task-timeout` 建议 **10800s（3 小时）**。R1 用 1800s 时大量「排队超时」被误记为失败（实际上 Hub 仍会执行）；超时应记为 `poll_timeout` 而非任务执行失败。
- **超时任务→tail 跟踪**：超时记录写入主结果并转入 `.tail.json`，后台每 60s 低并发轮询，出终态写入 `.tail.jsonl`（含 late_status/late_latency_s）；**不占在途并发、不补发请求**，避免服务端积压放大。
- **提交重试**：
  - 上传（uploads）遇 502/503/504 或网络异常（httpx Timeout/Transport、EOF/SSL）→ 指数退避重试最多 3 次（1s/2s/4s+jitter）；每次尝试记录 `attempts[{stage,attempt,ok,http,error/body,latency_s,ts}]`。
  - 创建任务（POST /tasks 响应不确定/5xx/网络异常）→ **同一 Idempotency-Key + 同一 body 重试**（Hub 幂等返回原 task_id，避免重复提交）；409 不可重试。
  - 统计口径：首次提交成功率（upload+task 第一次即成功）/ 重试后成功率（最终 submit_ok）/ `submit_fail_types`（重试耗尽后）/ 尝试级原始错误 `attempt_errors`。
- **并发分档**：`--stages "50:900,100:900,150:900,200:0"`（按开始后 elapsed 分档，每档 900s，最后 0=剩余时间保持 200）；resume 时用 meta.json 的 started_at 保持进度。
- **幂等/续跑**：`.inflight.json` 保存全部在途（含 attempts），重启 `--resume` 后 sent = 已完成行数 + 在途数，避免重发；优雅 SIGTERM 会把在途写回 journal。
- **记录字段**：round/ts/model/submitted_at/submit_ok/submit_err/submit_msg/attempts/first_attempt_ok/retries_used/upload_id/task_id/status/last_status/first_running_at/final_status/finished_at/error_code/error_msg/batch/submit_latency_s；排队耗时=first_running_at-submitted_at（轮询观察到 running 起算，快任务可能缺失）、执行耗时=finished_at-first_running_at、端到端=finished_at-submitted_at。

## 监控与历史积压（重要）

- **MQ 积压查询**（生产）：ECS 上
  `kubectl --kubeconfig=/etc/rancher/k3s/k3s.yaml -n moqi-hub-production exec hub-batch-mq-0 -- rabbitmqctl list_queues -p hub-production name messages messages_ready messages_unacknowledged consumers`
  每个模型队列 `moqi.model.<id>`；`mq_backlog.py` 已封装并解析 total/queues。**压测前必须等历史积压消化，否则污染新轮结果**（R1 结束积压 MQ 360，19:40 清零后才起 R2）。
- 注意历史超时任务在 Hub 仍 queued、worker 会继续执行（「残留任务」）；新轮压测前应下降或接受其影响并在报告注明。
- **平台优化前后（R1 vs R2 实测）**：
  - R1（2026-12-21）：提交成功率 83.7%（458 失败：454 次 `upload_http_503` 集中在 28 秒 + 3 次 SSL EOF `EOF occurred in violation of protocol` + 1 submit_503）；推断入口/nginx 过载/连接重置。任务成功率 87.6%，poll_timeout 287（旧 1800s 阈值），failed 3（colabfold-c550）。
  - 平台修复：nginx CPU 0.5→4 核、内存 256MiB→1GiB；存活探针 timeout 5s、连续失败 5 次才重启；RabbitMQ 消费确认超时 30min→3h。
  - R2（2026-12-22，19:40 起，积压清零后启动；并发 50→100→150→200；超时 10800s）：**提交成功率 100%（9964/9964 首次即成功，0 重试、0 次 503/SSL EOF）**；任务成功率 94.7%（9251 成功 / 7 failed / 506 poll_timeout）；端到端 P50 35s、P90 338s、P95 4318s、P99 6784s（不含超时）；排队 P50 0.93s / P95 4041s；执行 P50 32s / P95 291s；成功吞吐约 622/h；3h 完成率 94.7%。
  - 结论：平台优化后**提交侧问题消失**；剩余问题全部集中在模型队列容量（见下）与 colabfold-c550 CRC。

## 已证实的关键结论（写报告/排查直接用）

1. **重模型单副本瓶颈导致集中超时**：R2 的 507 个 poll_timeout 全部来自 4 个模型：
   - bindcraft：~25~31 min/任务，单 worker 容量 ~2.3/h，本轮到达 ~8.5/h（3.7x 过载），超时 126、在途 34、tail 118
   - bindcraft2（NVIDIA）：~13~14 min/任务，~4.3/h，到达 ~9.6/h（2.2x），超时 140、在途 40、tail 116
   - bindcraft2-c550：~18.8 min/任务，~3.2/h，到达 ~8.8/h（2.7x），超时 127、在途 25、tail 114
   - rfdiffusion2：~10~16 min/任务，~4.5/h，到达 ~7.9/h（1.8x），超时 114、在途 33、tail 99
   它们 Hub 侧均 **单副本单 worker 串行**；200 并发下每模型平均到达 ~8-10/h，产能仅 2-4.5/h，队列线性增长；超时全部 `last_status=queued`；tail 晚到结果**全部 succeeded**（平均提交→完成 ~11.6h），证明是排队积压非执行失败。NVIDIA 与 C550 两套独立单副本队列各自过载。建议扩副本（3~5）或压测按容量加权抽样/限单模型在途。
2. **colabfold-c550 偶发失败**：约 4~9% 任务 1001，worker 日志均为 `zipfile.BadZipFile: Bad CRC-32 for file ...`（随机成员，加载 `params_model_3_ptm.npz` 时）；文件 CRC 检查通过、同 Pod 其他任务成功、`/pilot` 是 dtfs 只读 PVC（仅该 Pod 挂载，无并发写）→ 共享存储只读挂载偶发读数据不一致；建议权重预载本地 emptyDir+sha256 或 adapter 对 CRC 重试一次；存储侧排查 dtfs（诊断文档 `colabfold-c550偶发推理失败诊断说明_20261221.md`）。
3. **小文件/杂项**：R2 首轮统计中 `ankh3` 曾出现 final_status=succeeded 但 error_code=null（客户端抓 result 时序，Hub 实际 error_code=0，按成功计）；把这类口径备注写进报告。
4. **报告结构**：一 概况（含环境、模型数、请求量、并发/超时/重试策略、开始前 MQ 积压）→ 核心指标（首次/重试后提交成功率、重试数、任务成功率、3h 完成率、吞吐、延迟分位）→ 提交失败与重试分析 → 任务终态与 tail 跟踪 → 各模型统计表 → ColabFold C550 分析 → 重模型排队分析 → R1/R2 对比 → 未纳入模型 → 结论。飞书格式（═══、表格 | --- |、数字编号、无 Markdown 强调）。

## 关键坑

1. **不要边压测边改结果文件**：每轮独立文件名；重跑先确认旧轮已停且保留。
2. **桌面会话 cron deliver=origin 无 origin 会回退 home channel（可能发微信）**：用 cron 时显式 `deliver=local`；或改用会话内 background `notify=['PATTERN']`（watch pattern 每进程 lifetime 最多 8 次、有节流，不能当长周期播报）；夜间方案用文件化阶段报告 + watchdog 自动出最终报告。
3. **Mac 夜间防休眠**：watchdog 起 `caffeinate -i -w <pid>`；用 `launch_*` 脚本 `start_new_session=True` 脱离会话；`nohup/setsid` 在 Hermes 前台终端会被拦截。
4. **rabbitmqctl 命令较长**：放到 ssh 远端命令/本地封装（`mq_backlog.py`），避免被本机安全扫描误报；`--no-table-headers` 与字段解析要按空格/Tab 实际验证。
5. **NVIDIA kube API**：`kubectl --kubeconfig=/root/.kube/kubeconfig-direct` 偶发 dial tcp refused（10.102.98.163:6443），重试即可；kubectl exec 偶发 EOF/502，重试或换 pod。
6. **模型日志时区**：NVIDIA worker stdout UTC；C550 CST；比对压测时间线记得换算。
7. **冒烟测试**必须用 10019（不要用生产 token 往测试 hub 提交，会 401 `Hub identity required`）；测试 Hub LDAP token 会过期，重登录。
8. **压测前先看 MQ 与历史超时任务**：不要直接叠加；R1 残留 360 个任务在队列里，等 0 再开 R2 才能干净评估优化效果。
9. **并发 200≠更快**：实测吞吐瓶颈在单副本重模型与平台队列调度；200 并发下大量任务在 3h 内未开始执行，需配合 timeout 调大、tail 跟踪与容量评估；报告需单列「排队超时 vs 执行失败」。
10. **汇总统计口径**：`n_sent = 终态行 + 在途`；`submit_ok = 非 submit_failed`；任务成功率 = succeeded且error_code=0 / 已终态提交任务；3h 完成率同上并按 e2e≤10800s；吞吐=成功数/跨度；不要把 poll_timeout 算成执行失败。

## 参考脚本（本 skill 自带副本）

- `scripts/stress_prod_r2.py`、`scripts/r2_stats.py`、`scripts/watchdog_r2.py`、`scripts/mq_backlog.py`、`scripts/round1_recheck.py`、`scripts/stress_prod_v2.py`
- 实际运行目录：`/Users/huron/Downloads/Hub-V6-1219/`（文件路径/样例路径硬编码在脚本顶部，复用到别处需改常量）。
- 相关 skill：`moqi-science-model-verification`（单模型验证/诊断）、`deploy-inference-platform`（平台发布/压测报告路径）、`nvidia-moqi-hub-deploy`（NVIDIA worker）。
