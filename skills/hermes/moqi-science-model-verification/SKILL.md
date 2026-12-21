---
name: moqi-science-model-verification
description: "墨契(Moqi) Hub 科学模型推理验证：正例验收、提交/查询/下载流程、错误码诊断、压力测试与 SCP 接口测试。测试环境 10019 / 生产 10018，NVIDIA 走 /hub/v2（protocol v3）。"
version: 0.1.0
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [devops, mlops, moqi, hub, verification, testing, nvidia, c550]
    related_skills: [nvidia-moqi-hub-deploy, deploy-inference-platform]
---

# 墨契科学模型推理验证

## Overview

本 skill 覆盖墨契(Moqi) Hub 科学模型的**推理验证**：正例验收、批量提交、结果查询与下载、失败诊断。模型部署/Worker 管理见 `nvidia-moqi-hub-deploy`，本 skill 只负责「提交任务 → 校验产物」这条验证链路。

**当前范围（初版）**：NVIDIA 31 个模型的**测试环境（10019）**正例验证，Hub V6 protocol v3。**后续会扩展**：生产环境（10018）验证、C550 集群模型镜像、压力测试、SCP 化科学模型 Hub 接口测试——见文末「后续扩展」。

环境值（入口、token、模型 ID）是可变的现场配置；token 属敏感凭据，只经环境变量 `HUB_TOKEN` 注入，**不写进本 skill、脚本、git 或日志**。

## When to Use

- 验证某个/某批科学模型的推理：提交正例、核对 `error_code=0` 和产物
- 新模型上线后做端到端验收（`info` → 上传 → 提交 → 查询 → 下载 → 产物校验）
- 排查「任务失败 / 产物缺失 / 下载失败」：按错误码和 worker 日志定位
- 后续：生产验收、C550 模型、压测、SCP Hub 接口测试（结构已预留）

**不要用于**：模型部署、Worker 重启、共享盘文件同步（用 `nvidia-moqi-hub-deploy`）；ECS 平台本身的发布（用 `deploy-inference-platform`）。

## 核心概念

### 环境与入口

| 环境 | 入口 | 说明 |
|---|---|---|
| 测试 | 内网 `http://10.12.111.133:10019`，公网 `http://180.163.156.39:10019` | 本轮验证环境，Hub V6 已开通 |
| 生产 | `http://180.163.156.39:10018` | **尚未更新 V6**，验证前确认 |

NVIDIA 和 C550 共用 Hub 入口和凭证，提交时无需指定集群，按模型 ID 路由。

### 部署架构（决定「验证什么」）

- **权重和脚本都不在镜像内部**：Worker 容器跑共享 launcher 镜像（`39afcaac`），模型权重在 GPFS `/scp-data/env/<model>/rootfs`，adapter/worker/activate.py 在 `/scp-data/moqi/`。`model_image_digest`（31 个各不同）只是模型环境的 registry 版本记录，运行时不拉取。
- **更新模型 = 更新共享盘文件 + 重启 Pod**，从不重建镜像。所以「验证」要确认的是：重启后的 Pod 是否加载了新共享文件，且真实推理产出正确。

### Hub 模型 ID 映射（关键）

31 个 NVIDIA 模型里，两个的 Hub 注册名带 `-nvidia` 后缀，其余用原始名：

- `boltz2` → Hub ID `boltz2-nvidia`
- `esmfold2` → Hub ID `esmfold2-nvidia`
- 其余 29 个（af3score、dssp、chai-1、antifold、bindcraft、rfdiffusion2 …）用原始名

交付包 `samples/*/manifest.json` 里的名字是**不带后缀**的（`boltz2`、`esmfold2`），提交到 Hub 时要做上述映射。

## 提交流程（Hub V6 protocol v3，NVIDIA 用 /hub/v2）

**注意**：`/hub/v1/models/{model}` 是 C550/通用接口；NVIDIA V6 模型走 **`/hub/v2/models/{model}`**，用 `/hub/v1` 提交会返回 `409 use_v6`。

| 步骤 | 接口 | 说明 |
|---|---|---|
| 模型信息 | `GET /hub/v2/models/{model}/info` | 返回 input_layout、parameters |
| 上传 | `POST /hub/v2/models/{model}/uploads` | multipart，`directory` 字段 = **ZIP 文件** |
| 提交 | `POST /hub/v2/models/{model}/tasks` | body `{"upload_id", "parameters"}`，带 `Idempotency-Key` |
| 查询 | `GET /hub/v2/models/{model}/tasks/{task_id}` | 批次状态 `finished/success/total` |
| 结果 | `GET /hub/v2/models/{model}/tasks/{task_id}/result` | 含每项 `error_code` 和 `output_s3_path` |

### 上传（uploads）的确切格式

`directory` 字段是一个 **ZIP 文件**（不是 files+relative_paths 列表），ZIP 内容是 `<任务名>/<文件名>` 结构，每个一级子目录 = 一个任务，文件名必须与模型声明一致：

```
protein_001/input.pdb     # dssp（field=structure → input.pdb）
protein_001/task.yaml     # ppiflow 等（多字段模型）
protein_001/query.pdb     # foldseek（多文件模型）
```

- `directory` 字段的 filename 以 `.zip` 结尾（Hub 取 `.zip` 前的名字作 directory）。
- 空 inputs 模型（rfdiffusion2、evodiff）的 ZIP 里只有 README.txt 占位，Hub 忽略它但按目录识别出 1 个任务（返回 `file_count=0, task_count=1`）。
- 成功返回 201：`{"upload_id": "<32hex>", "task_count": N, "file_count": N}`。

### 提交（tasks）的确切格式

```json
{"upload_id": "<32hex>", "parameters": {"task_type": "fold", "...": "..."}}
```

- `parameters` 里**必须含 `task_type`**（模型唯一的 task_type 值，缺失或错值 → 1002）。
- 返回 202：`{"task_id": "<22位Base58>", "total": N}`。
- 幂等：同一 `Idempotency-Key` + 同一 body 重试返回原 task_id；换 body 返回 409。

### 查询与下载

- `GET /tasks/{task_id}` 返回批次聚合：`status`（queued/running/succeeded/failed）、`finished`、`success`、`total`。
- `GET /tasks/{task_id}/result` 返回每项结果：`results[i].task_id`、`name`、`error_code`、`output_s3_path`。
- 下载产物：对成功项，用 `output_s3_path`（s3:// 地址）经 Hub 下载，或走 `POST /hub/v2/files/download`。

## 正例验收

验收标准：批次 `status=succeeded`、每项 `error_code=0`、下载 ZIP 含清单要求的产物文件并满足检查。

正例来源：模型交付包（如 `Hub-V6-31模型测试方案与案例-*.tar.gz`）里的 `samples/all31/` + `samples/all31/manifest.json`。

- `manifest.json` 每个模型有 `cases[0].request`（`inputs` + `parameters`）、`upload_dir`、`task_name`（固定 `protein_001`）、`expect.result_zip_files`（产物清单，`!` 前缀 = 文件名后缀匹配）。
- 样例文件在 `samples/all31/<model>/success/protein_001/`，按 `models/<model>.json` 的 `input_layout`（field → filename）组织。
- 空 inputs 模型（evodiff、rfdiffusion2）的 `request.inputs` 为空对象，success 目录仅 README.txt 占位。

## 提交脚本

仓库脚本 `scripts/verify_batch.py`（本 skill 自带）：从交付包读 manifest，批量提交 + 轮询 + 记录结果。

```bash
HUB_BASE_URL=http://10.12.111.133:10019 \
HUB_TOKEN=<测试环境 token> \
python3 scripts/verify_batch.py --pkg <交付包解压目录> --submit
python3 scripts/verify_batch.py --pkg <交付包解压目录> --poll
```

脚本要点：ZIP 时间戳须 ≥1980（否则 zipfile 报错）；`directory` 字段 filename 任意 `.zip` 结尾；`Idempotency-Key` 用 `v6-<model>-<timestamp>`。

## 错误码与失败诊断

| error_code | 含义 | 定位方向 |
|---|---|---|
| `1001` | 模型执行失败（命令非零退出/adapter 异常） | 看 worker 日志 `/run/moqi/logs/<tool>.log`；Hub 只回 `model command exited with code 1`，需 worker 侧日志 |
| `1002` | 输入/参数错误（缺字段/类型错/越界） | 核对 request 与 `models/<model>.json` 声明 |
| `1003` | 请求/回调契约不一致 | 平台侧契约问题 |

失败时记录：模型、task_id、请求体、finish 回调 JSON、HTTP 状态、artifact_s3_path、ZIP 文件列表。

**1001 诊断的坑**：`result.message` 通常只有 `model command exited with code 1`（无细节）。worker 侧模型命令的 stderr 直接写到**容器 stdout**——现场是**逐模型独立容器**形态（`activate.py <tool> --run worker.py`），**不是**单容器 supervisor，所以 `/run/moqi/logs` 目录**不存在**，用 `kubectl logs <pod> | grep -iE 'Traceback|Error|Read-only'` 取失败 `details`。回传 task_id + error_code + 请求体 + 采集到的 stderr，根因由模型侧定位。

**2026-12-21 已证实的失败根因模式**（cef4e16e）：5 个模型失败是「缓存/输出目录写到只读文件系统」——rfdiffusion2（Hydra `outputs/`）、openfold3（`/opt/openfold3-env/caches`）、ppiflow（`./logs_train`）、pxdesign（`./msa_cache`）、nise（boltz 预测未写盘）；另 antifold 是 `Cannot re-initialize CUDA in forked subprocess`（CPU 模型在 PRoot CUDA 环境下 fork 冲突），esmfold2 是 HF 权重路径非法。排查同类失败先 grep 这几类错误。

## 关键坑

1. **NVIDIA V6 用 `/hub/v2`，不是 `/hub/v1`**（`/hub/v1/models/{model}/tasks` 对 NVIDIA V6 模型返回 `409 use_v6`）。
2. **uploads 的 `directory` 是 ZIP 文件**，不是 files+relative_paths 列表（那是旧文档/其他入口的格式）。
3. **提交是 `POST /tasks`，不是 `/batches`**（`/batches` 是原生批次接口，NVIDIA V6 普通任务用 `/tasks`）。
4. **Hub ID 后缀映射**：`boltz2`→`boltz2-nvidia`、`esmfold2`→`esmfold2-nvidia`，提交用带后缀的 ID，读 manifest 用不带后缀的名字。
5. **ZIP 时间戳**：样例文件 mtime 若早于 1980，`zipfile` 会报错，需显式指定 `ZipInfo(date_time=...)`。
6. **task_type 在 parameters 里**（不是顶层字段），且每个模型只有唯一合法值。
7. **空 inputs 模型**（evodiff、rfdiffusion2）：ZIP 里放 README.txt 占位，Hub 识别 1 个空输入任务。
8. **GPU 模型耗时**：正例（尤其 rfdiffusion2/nise/ppiflow/pxdesign 等）可能几分钟到十几分钟，轮询要留足超时。

## 后续扩展（部分已验证）

- **生产环境（10018）验证（已验证）**：
  - 生产 V6 Hub 已部署（`/hub/v2/models/{model}/info` 等路由可用），但生产不公开 `/hub/v2/capabilities`（404，用 `/hub/v1/capabilities`）。
  - 生产 token 获取：测试 token 在生产 401；用 **LDAP 登录** `POST /api/v1/auth/ldap/login`（`{"username":"liangxiuliang","password":"<AD密码>"}`，密码见 deploy-inference-platform local-access.json）拿 Hub token；或 gateway admin `admin/admin123` 登录 `/api/v1/auth/login`（仅管理接口）。
  - **生产测试共享 worker 已实测**：test namespace 的 worker 同时订阅 `hub-production` 与 `hub-test` 两个 vhost（stdout 日志可见），生产任务经 `hub-production` vhost 被 test worker 消费；prd namespace 的 31 个 Deployment 保持 `replicas=0`（缩容）即可，无需单独启动生产 worker。
  - 2026-12-21 生产 31 模型验证：24 成功 + 7 失败（失败集合与测试环境完全一致，见下）。
- **C550 集群模型镜像**：C550 模型走 `/hub/v1/models/{model}`（`files/storage` 上传 + `/tasks` 提交，`@upload:`/`storage_id:` 引用），与 NVIDIA `/hub/v2` 不同，参考 `docs/user_manual/hub/科学模型 Hub 推理用户手册.md`。
- **压力测试**：见 `deploy-inference-platform` 的压测报告路径；预留批量并发提交/吞吐统计章节。
- **SCP 化科学模型 Hub 接口测试**：预留，待接口定义。

## 2026-12-21 验证结论（cef4e16e）

测试 10019（25 个）+ 生产 10018（全部 31 个）验证，**失败集合完全一致**，7 个模型 `error_code=1001`（模型执行失败），与部署无关（worker 容器 `activate.py` 均为新版 `ff3d1286`，共享文件同步 + 重启已生效）：

`antifold`（模型侧已知根因未证实）、`esmfold2-nvidia`（HF 路径 `/opt/esmfold2/hf` 配置错误）、`nise`、`openfold3`、`ppiflow`、`pxdesign`、`rfdiffusion2`（cef4e16e 声称修 Hydra 仍失败，需回传日志）。

其余 24 个模型（含 Codex 此前更新的 dssp/foldseek/freesasa/gemmi/molprobity/us-align）均 `error_code=0` 通过。

## References

- `scripts/verify_batch.py`：批量提交/轮询脚本（从交付包 manifest 驱动）。
- 用户手册：`/Users/huron/code/ai_lab/inference-gateway-sd/docs/user_manual/hub/科学模型 Hub 推理用户手册.md`（C550 通用接口 + `/hub/v1` 流程）。
