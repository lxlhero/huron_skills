---
name: moqi-science-model-verification
description: "墨契(Moqi) Hub 科学模型单模型/批量推理验证与复测：V6 API 提交流程、正例验收、NVIDIA/C550 统一接口、1001 失败诊断、adapter 更新后的 Hub 侧重启与复测流程。压测见 moqi-hub-stress-test。"
version: 0.2.0
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [devops, mlops, moqi, hub, verification, testing, nvidia, c550]
    related_skills: [moqi-hub-stress-test, nvidia-moqi-hub-deploy, c550-deploy-scimodel, deploy-inference-platform]
---

# 墨契科学模型推理验证

## Overview

本 skill 覆盖墨契(Moqi) Hub 科学模型的**推理验证与复测**：正例验收、批量提交、结果查询与下载、1001 失败诊断、模型侧 adapter 更新后的 Hub 侧核对/重启/复测流程。**压力测试**单独见 `moqi-hub-stress-test`。

当前范围（2026-12-22）：生产 / 测试 Hub V6（protocol v3），**NVIDIA 31 + C550 34 = 65 个注册模型**，NVIDIA 与 C550 共用同一套 `/hub/v2` 接口与 token（按 model_id 路由）。验证状态：**65/65 通过（2026-12-22 已全部覆盖；pxdesign 第五轮通过，nise 第四轮、mmseqs C550 通过；均待同步生产 Hub）**。

凭据原则：token 只经环境变量 `HUB_TOKEN` 或 `~/.hermes/secrets/` 文件读取，**不写进 skill、脚本、git、日志或聊天**。

## When to Use

- 验证单个/某批科学模型推理（正例提交 → error_code=0 → 产物校验）
- 模型侧提交新 adapter 后做 Hub 侧复测（核对哈希 → 重启 worker → 提交原失败请求 → 回传结果/文档）
- 排查 1001 / 任务失败 / 产物缺失 / 下载失败（取 worker stdout 日志定位）
- 不用于：模型部署/worker 运维细节（用 `nvidia-moqi-hub-deploy`、`c550-deploy-scimodel`）；压测（用 `moqi-hub-stress-test`）。

## 环境与入口

| 项 | 值 |
| --- | --- |
| 测试 Hub | `http://10.12.111.133:10019`（内网），V6 测试环境 |
| 生产 Hub | `https://moqi.intern-ai.org.cn`（生产 V6，压测/生产验证用）；内网旧入口 `http://10.12.111.133:10018`（`/browse`） |
| 能力列表 | `GET /hub/v1/capabilities` → `capabilities` 是数组，取 `id == "scientific-models"` 的 `model_ids`（65 个）。注意不是顶层 `model_ids`；`/hub/v2/capabilities` 是 404 |
| 测试 token | 用 `POST http://10.12.111.133:10019/api/v1/auth/ldap/login`（`{"username":..., "password":...}`）拿 token，或现场测试 token。⚠️ 生产全权限 token 虽能 GET 10019 capabilities（200），但 10019 提交 upload 会 401 `Hub identity required`，**提交必须用 10019 的 LDAP token** |
| 生产 token | `~/.hermes/secrets/moqi_hub_token`（全权限，Bearer）；生产 LDAP 登录也可取 token |
| ECS 跳板 | `ssh -i ~/.ssh/id_ed25519_ailab -p 35208 root@10.12.111.133` |
| NVIDIA worker | ECS 上 `kubectl --kubeconfig=/root/.kube/kubeconfig-direct -n test ...`；日志时间戳为 **UTC**（+8 = CST） |
| C550 worker | ECS 上 `kubectl --kubeconfig=/etc/scimodel-c550/config-vc-muxi-h3c-scp -n test ...`；Pod 名 `<model>-c550-v6-*`；日志时间戳为 CST |

**统一接口说明（重要）**：NVIDIA 与 C550 版本全部走同一套 Hub V6 API（`/hub/v2/models/{model}/...`），同一 token、同一 capabilities 列表，请求里没有 cluster 参数；Hub 按 `model_id` 路由到 NVIDIA / C550 各自的队列与 worker。但后端执行链路分开（每个 model 独立 MQ 队列 `moqi.model.<id>`、独立 worker/副本）。双版本模型靠不同 model_id 区分，命名不对称：NVIDIA 的 boltz2/esmfold2 注册为 `boltz2-nvidia`/`esmfold2-nvidia`，C550 对应为 `boltz2`/`esmfold2`；其余 C550 版本通常加 `-c550` 后缀。65 个中有 11 组双版本：antifold、bindcraft2、boltz2、chai-1、colabfold、esmfold2、igfold、ligandmpnn、nise、rfd4-proteina、rfdiffusion3。

**样例来源**
- NVIDIA：`/Users/huron/Downloads/Hub-V6-1219/Hub-V6-1219-交付包-20261220/pkg/samples/all31/`（`manifest.json`：`cases[0].request.parameters`（含 task_type）、`expect.result_zip_files`、`checks`；样例在 `<model>/success/`）
- C550：`/Users/huron/Downloads/C550-V6-20261221/C550-V6-20261221/toolkit/<model>/`（`parameters.json` + `samples.zip`；`index.csv` 34 个模型 ID）

## V6 API 流程（NVIDIA / C550 统一）

| 步骤 | 接口 | 说明 |
| --- | --- | --- |
| info | `GET /hub/v2/models/{model}/info` | input_layout、parameters schema |
| upload | `POST /hub/v2/models/{model}/uploads` | multipart `directory=@samples.zip`（ZIP 字段必须是文件，filename 以 .zip 结尾；ZIP 内 `<任务名>/<文件>`，一级子目录=1 任务）；返回 201 + `upload_id` |
| submit | `POST /hub/v2/models/{model}/tasks` | `{"upload_id","parameters"}`，带 `Idempotency-Key`；返回 202 + `task_id`（22 位 Base58）；同一 key+同 body 重试返回原 task_id，换 body 409 |
| poll | `GET /hub/v2/models/{model}/tasks/{task_id}` | 返回 `status`(queued/running/succeeded/failed/...)、`finished/success/total`、`message` |
| result | `GET /hub/v2/models/{model}/tasks/{task_id}/result` | `results[0].error_code`、`message`、`output_s3_path` |
| download | `POST /hub/v2/files/download` | body `{"task_id": "<item task_id>", "output_s3_path": "s3://..."}` → ZIP 二进制 |

- `parameters` 必须含 `task_type`（模型唯一值，缺/错→1002）。
- ZIP 时间戳须 ≥1980，用 `zipfile.ZipInfo(date_time=(2026,1,1,0,0,0))` 构造。
- 产物校验：按 manifest `expect.result_zip_files` / `checks`（如 antifold `input_HL.csv`+`input_HL.fasta`；esmfold2 `structure.cif`+`confidence.json`；nise `nise_cli_args.json` + `sampling_dataframes/iter_*_data.pkl` + `sampled_backbones/iter_*/backbone_queue.txt` 等；mmseqs `result_prediction.m8`+`.dbtype`）。

## 复测脚本（/Users/huron/Downloads/Hub-V6-1219/）

- `retest_4.py` / `retest_2.py` / `retest_one.py`：按 manifest 提交并轮询（环境变量 `HUB_BASE_URL`、`HUB_TOKEN`）；`retest_one.py --submit <model>` + `retest_one_poll.py` 支持单模型与 `--params-override`。
- `test_mmseqs.py`：C550 toolkit 提交/下载（`--submit`/`--poll`）。
- `submit_c550.py`（C550 交付包目录）：34 模型批量提交。
- skill 自带 `scripts/verify_batch.py`：manifest 批量提交/轮询。
- 结果文件写到 `retest-*-results.json`，含 task_id、status、message、result。

## Hub 侧 adapter 更新标准流程（模型侧提交新 adapter 后）

1. **核对哈希**（任一挂载 /scp-data 的 worker Pod 内）：`sha256sum /scp-data/moqi/<model>/<model>_adapter.py` 与执行说明一致；`/scp-data/moqi/sitecustomize.py` 应不存在（预期 `LEGACY_ABSENT`）；共享运行时（`activate.py`、`runtime/sitecustomize.py`、`runtime/worker.py`）哈希与说明一致。
2. **检查 init 容器**：`kubectl get deploy <model> -n test -o jsonpath='{.spec.template.spec.initContainers[*].name} {.spec.template.spec.initContainers[*].args}'`。`esmfold2-nvidia` 等带 `verify-release` init，其 `args[2]` = 期望 adapter sha256，模型侧更新 adapter 后必须 json-patch 更新（否则新 Pod Init CrashLoop `release mismatch: adapter`）；`pxdesign`/`nise` 等无 init。
3. **只重建目标模型 worker**：`kubectl --kubeconfig=/root/.kube/kubeconfig-direct -n test rollout restart deploy/<model>`，`rollout status --timeout=300s`，新 Pod 1/1 Running 且 AGE 小；**不要重启无关 Deployment**。
4. **可选 graft 检查**（新 Pod 内）：`/usr/include/features.h`、`/usr/include/x86_64-linux-gnu/sys/cdefs.h`、`/usr/local/cuda/bin/nvcc`、`/usr/bin/g++`、`/root/.cache` 可写。注意 nise rootfs 的 CUDA 为 12.6 运行时、无 nvcc 属正常。
5. **提交原失败请求复测**：使用与上一轮相同样例和 parameters（不要改模板），先提交一个模型并记录，再提交第二个；nise 若失败且报 kernel/tri_mul_out，可按说明用 `--params-override '{"boltz2_disable_kernels": true}'` 复测最多 1 次。
6. **回传结果**：模型/task_id/提交时间/最终状态/error_code/完整 `result.message`+`details.reason`/产物列表；失败时取该 Pod `kubectl logs <pod> -c worker`（stdout，含 Traceback）；结果文档写到 `/Users/huron/code/ai_lab/tmp/nvidia_model_20261220/`（按 `<主题>_<日期>.md` 命名，飞书格式）。

## 错误码与 1001 失败诊断

| error_code | 含义 | 定位 |
| --- | --- | --- |
| 1001 | 模型执行失败（非零退出/adapter 异常） | 查 worker 容器 stdout（kubectl logs） |
| 1002 | 输入/参数错误 | 核对 parameters / input_layout |
| 1003 | 请求/回调契约不一致 | 平台侧 |

**日志位置坑**：worker 是逐模型独立容器（`activate.py <tool> --run worker.py`），**没有 `/run/moqi/logs`**，失败堆栈在**容器 stdout**（`kubectl logs <pod> -c worker`）；V6 finish 不回传 stderr_tail，但新 adapter 会把 boltz/异常尾部摘要放进 `result.message` 与 `details.reason`。NVIDIA pod 日志是 UTC，C550 是 CST。

**已证实的失败根因库（2026-12-21~22）**
- 只读文件系统写缓存/输出：rfdiffusion2 Hydra `outputs/`、openfold3 `/opt/openfold3-env/caches`、ppiflow `./logs_train`、pxdesign `./msa_cache`（多轮已修）。
- antifold：CPU 模型在 PRoot CUDA 环境中 DataLoader fork 冲突（`Cannot re-initialize CUDA in forked subprocess`）→ spawn/单进程；后又出 DataLoader wrapper TypeError（已修）。
- esmfold2-nvidia：HF 权重路径 `/opt/esmfold2/hf` 非法；第二轮改为按候选列表解析 `/scp-data/weights/esmfold2`（需权重目录含 config.json，且 verify-release args[2] 需同步）。
- nise：早期 pynvml `NVMLError_NoPermission` → boltz 预测未写盘；第二轮 pynvml 兼容层仍漏 `nvmlDeviceGetMemoryInfo`；第四轮（commit d63facbb）修复后通过。
- pxdesign 多轮递进：CUDA_HOME 缺失 → `which c++`（rootfs 无 /etc，`/usr/bin/c++` 指向 `/etc/alternatives/c++` 悬空）→ DeepSpeed 编译 `features.h` 缺失（rootfs `/usr/include` 未在 g++ 搜索路径）→ ProteinMPNN 子进程 Protenix `FusedLayerNorm` 缺 `fastfold_layer_norm_cuda` 触发 JIT，`layer_norm.py` 把 build_directory 硬编码到只读 site-packages 导致创建 lock 失败 `OSError [Errno 30] Read-only file system`（第五轮 commit a5219286 用 `MOQI_TORCH_BUILD_FALLBACK` + runtime `_install_torch_build_fallback` 修复后通过；全流程含首次编译约 19 分钟）。
- colabfold-c550：偶发 1001，加载 `params_model_3_ptm.npz` 时 `zipfile.BadZipFile: Bad CRC-32`（随机成员）；文件本身校验通过、同 Pod 其他任务成功、`/pilot` 为 dtfs 只读挂载且仅此 Pod 挂载 → 只读 dtfs 高并发读偶发数据不一致（非模型/输入问题）；建议权重预载本地 emptyDir+sha256 或 CRC 重试，另已给存储侧排查材料（文档 `colabfold-c550偶发推理失败诊断说明_20261221.md`）。

## 验证状态快照（2026-12-22）

- 65 个注册模型：全部走 `/hub/v2` V6 接口；测试 Hub 10019 已验证通过 **65/65**（NVIDIA 31/31，C550 34/34；pxdesign 第 5 轮、nise 第 4 轮、mmseqs C550 当日通过；生产同步待推进）。
- 修复轮次参考提交：cef4e16e → 4ea080e2 → 294532c9 → 2c950469 → d63facbb → a5219286（最新，pxdesign 第 5 轮）。
- 生产 Hub（10018）仅部分同步；修复验证统一先在测试 Hub 10019 通过，再同步生产。
- 压测池 2026-12-22 为 62 个模型（NVIDIA 29 + C550 33；不含 pxdesign、nise、mmseqs；三者已通过测试 Hub，生产同步后可扩到 65；pxdesign 单任务约 19 分钟、属重模型）。

## 关键坑

1. `/hub/v1/models/{model}/tasks` 对 V6 模型返回 409 use_v6，必须 `/hub/v2`。
2. 上传 `directory` 是 ZIP 文件；空 inputs 模型 ZIP 放 README.txt 占位（file_count=0, task_count=1）。
3. Hub ID 后缀映射：manifest 名 `boltz2`→`boltz2-nvidia`、`esmfold2`→`esmfold2-nvidia`；C550 的 `boltz2`/`esmfold2` 是另一个模型（不带后缀），不要混。
4. 10019 提交必须用 10019 LDAP token；生产全权限 token 只能读 10019 能力列表，提交会 401。
5. capabilities 结构嵌套：`capabilities[]` 里的 `id=="scientific-models"` 才含 `model_ids`。
6. verify-release init args[2] = adapter 期望哈希；改 adapter 未改 args[2] → Pod Init CrashLoop。
7. 日志时区：NVIDIA worker 日志 UTC；C550 CST；对时间线时记得 +8。
8. 长耗时模型（bindcraft/bindcraft2/rfdiffusion2/pxdesign/nise）正例可能几分钟到几十分钟，轮询留足超时；nise 约 3-10 分钟、pxdesign 8 分钟+。
9. 重启 worker 前确认目标模型没有正在执行的任务（共享 worker 同时消费 test+prod 队列）；不要重启无关模型。
10. 模型侧 adapter 更新后必须确认新 Pod（rollout restart）而非仅换共享文件；旧进程不会热更新。

## References

- `scripts/verify_batch.py`：manifest 批量提交/轮询脚本。
- 压测 skill：`moqi-hub-stress-test`（生产/测试 Hub 大规模压测 runbook、脚本与经验）。
- 用户手册：`/Users/huron/code/ai_lab/inference-gateway-sd/docs/user_manual/hub/科学模型 Hub 推理用户手册.md`。
- 验证报告目录：`/Users/huron/code/ai_lab/tmp/nvidia_model_20261220/`（各轮 NVIDIA/C550 复测结果、colabfold 诊断、R2 压测报告）。
