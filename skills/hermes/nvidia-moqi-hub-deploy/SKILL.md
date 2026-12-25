---
name: nvidia-moqi-hub-deploy
description: "NVIDIA 科学模型在墨契(Moqi)平台部署/迁移/扩批/切 Worker/排障：GPFS 挂载 launcher、Hub 批次推理、模型运行实例、用户授权目录。"
version: 1.1.0
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [devops, mlops, nvidia, moqi, hub, k8s, gpu, mig, gpfs]
    related_skills: [deploy-inference-platform, c550-deploy-scimodel]
---

# NVIDIA 模型部署并接入墨契 (Moqi)

## Overview

墨契(Moqi)平台通过 GPFS 共享盘挂载 launcher，NVIDIA H200 节点（MIG 分片）上的常驻 Worker 消费 RabbitMQ 队列执行科学模型推理，Hub 提供批次推理、模型运行实例和用户授权。本 skill 覆盖 NVIDIA 模型从交付核对到生产切流的完整链路。测试入口 10019，生产入口 10018。

环境值（入口、SSH、kubeconfig、broker、镜像摘要、MIG 分片）是**可变的现场配置**，见 [references/platform-env.md](references/platform-env.md)，操作前先读并复核现场。已验证配置与故障细节见 [references/preview.md](references/preview.md)。

## 核心原则：生产测试共享一套 NVIDIA 镜像（强制）

- NVIDIA 模型 Worker 镜像**生产和测试共用一套**——一个模型只部署一个 Worker/Deployment，不存在「测试一套 + 生产一套」两套镜像。
- 「测试 / 生产」只是墨契**平台侧（Hub）**的区别（两个 Hub、两套 vhost/凭据/对象存储），不是 NVIDIA Worker 侧的区别。同一个 Worker 按 MQ 任务来源选择对应 Hub 回调。
- 原因：NVIDIA H200 资源紧张，不能一个模型部署两套。
- 当前状态（2026-12）：墨契平台**测试环境已更新到 V6（protocol v3）**，**生产环境尚未更新到 V6**。所有新版模型的验证一律先在测试环境进行，生产平台侧保持不动，验证通过后再推进生产。
- 更新模型时 Worker 镜像只改一份；「测试先验」是走测试 Hub 提交任务，而不是再起一套测试 Worker。

## When to Use

- NVIDIA 模型试点、扩批、切换现有 Worker（切流）
- 排查这条链路：Hub 批次、运行实例、用户授权、MIG、GPFS、RabbitMQ
- 生产和测试共享 Worker、权重常驻显存（resident）
- **不要用于**：C550 集群的科学模型部署（用 `c550-deploy-scimodel` / `c550-scientific-model-deploy`）；ECS 平台本身的蓝绿发布/审计/排障（用 `deploy-inference-platform`）

## 环境确认（第一步）

- 测试入口 10019 对应 NVIDIA `test`，生产入口 10018 对应 NVIDIA `prd`。
- 用户要求先测试时，生产只读。
- 需要调整 ECS 路由、鉴权或发布到生产时，结合 `deploy-inference-platform` 的当前发布流程。

## 部署流程

1. **核对交付**：读取模型交付的路径表和目标 GPFS 上的 `/scp-data/moqi/models.json`。核对模型 ID、解释器、adapter、任务、输入字段和后缀。路径表里的操作示例仅供比对，验证真实输入/输出契约时以实际 adapter 为准。
2. **镜像与挂载**：用 registry 核对 launcher 的 `linux/amd64`、摘要和入口。通用启动镜像接受 `args: ["<model>"]`，环境常驻 Worker 使用一个 Deployment 一个模型（v2 多模型进程模式另行验证）。将宿主机 `/mnt/shared-storage-user/scp-data` 以同名 `scp-data` 卷只读挂到 `/scp-data`。检查 `activate.py`、`runtime`、`models.json`、adapter 和 `env/<model>/rootfs` 可读，确保容器根文件系统允许 launcher 创建链接。
3. **冒烟**：在具备共享盘的 NVIDIA 节点先跑 `--check` 和 `--smoke`。现有集群使用 `hostNetwork: true` 和 `dnsPolicy: ClusterFirstWithHostNet`。每个 NVIDIA Worker 使用 `runtimeClassName: nvidia`，并在 `resources.limits` 显式申请一个 MIG 分片（按实测选 18 GB 或 71 GB，轻量工具也保留 18 GB）。探针用 `/usr/local/bin/python3 /scp-data/moqi/runtime/probe.py live|ready`。真实算例须覆盖实际权重加载和写入缓存。
4. **配置三处入口**：Hub 的 `HUB_PULL_MODELS` 登记 `info`、独立 worker token、`batch_input`（单文件用 `field/suffix`，多文件用 `fields`），并检查模型名与现有 HTTP binding 的冲突。平台管理用目标 Manager 可见的外部 `ModelInstance` 登记实际工作负载和副本状态。用户与授权读取其自身的 `HUB_ACCESS_CATALOG_ORIGIN`，检查它指向合并后的 capabilities 并包含每个模型的 POST operation。
5. **实测**：从目标入口用用户授权的 token 通过标准模型 API 实测：S3 签名 PUT、提交批次、RabbitMQ 消费、状态完成、ZIP 下载和产物校验。在可用 CPU、GPU 与显存配额内并行验证模型。分开核对 `/hub/v1/capabilities`、`/api/v1/model-instances` 和 `/api/v1/hub-access/admin/resources`（后两者需要平台管理登录）。授权目录可见和向具体用户授予权限是两个独立操作。
6. **迁移 Worker**：先用隔离队列完成实际推理，备份当前 pod template 和 strategy。沿用同一模型 ID、队列和 Hub 协议；有 GPU 余量时用滚动更新让新旧 Worker 短时并存。验收失败或用户缩小范围时恢复备份并复查稳定入口，清理失效候选和临时凭据。

## 共享 Worker 与权重常驻

- **生产/测试同模型**：两个 Hub 注册同一个实际 Worker，优先复用已占用显存分片的 Pod，运行实例按实际命名空间登记。保留两条现有 RabbitMQ vhost 连接和分别授权的 Worker token，把两路任务串行送到同一个推理进程。验收两路结果和跨环境批次隔离后，将重复的测试 Deployment 缩至 0，让测试 ModelInstance 指向实际共享负载。
- **权重常驻**：先核对现场 adapter 对 `MOQI_INFER_MODE=resident` 的支持，再用 `deploy/nvidia/launcher/render.py <model> worker --resident` 渲染。对已有工作负载可只改容器环境变量，保留显式 MIG、只读 GPFS、模型 ID、Secret 引用和 MQ 队列。用两个连续任务检验同一个 Worker 的结果与权重复用。若显存指标不可读，记录实际可见的模型加载日志和限制。切换失败时回滚对应 Worker Deployment。

## 模型侧修复部署（adapter / rootfs / 共享盘更新）

模型侧把新 adapter、runtime 文件或导出 rootfs 写入 GPFS `/scp-data/moqi` 后，旧 Worker 进程仍可能持有旧模块缓存，**必须重建目标模型的 Pod** 才会生效；不能只确认共享盘文件已更新就判定完成。

1. **核对共享盘**：在挂载 `/scp-data` 的 Worker 容器内核对 fix 单给出的 sha256：
   `sha256sum /scp-data/moqi/runtime/sitecustomize.py /scp-data/moqi/<model>/<model>_adapter.py /scp-data/moqi/activate.py /scp-data/moqi/runtime/worker.py /scp-data/moqi/models.json`；
   `/scp-data/moqi/sitecustomize.py` 必须不存在（`LEGACY_ABSENT`）。依赖变更的模型同时核对 `/scp-data/env/<model>/rootfs` 内包版本（如 EvoDiff 的 `biotite 1.6.0`、`biotraj 1.2.2`）。
2. **只重建目标模型**：先备份 Deployment yaml；执行 `kubectl --kubeconfig=/root/.kube/kubeconfig-direct -n test rollout restart deploy/<model>`，等待 `rollout status --timeout=300s`；不要重启无关模型。带 `verify-release` init 的模型先同步 `args[2]` adapter sha256。
3. **冷启动确认**：确认新 Pod AGE/startTime 已更新；只读代码根目录不得残留预热缓存（RFdiffusion2 检查 `/opt/RFdiffusion2/rf_diffusion/.cache` 不存在），任务缓存应落在任务 work 目录（`MOQI_SO3_CACHE_DIR`）。
4. **原失败请求复测**：用相同输入与原参数提交到目标 Hub，验收 `status=succeeded`、子项 `error_code=0`、S3 路径非空，同时核对 worker 日志 completed/settled。

**已落地案例（2026-12-25）**：
- RFdiffusion2：修复只读 `.cache`（adapter 注入 `MOQI_SO3_CACHE_DIR` + `runtime/sitecustomize.py` 重写 SO3 cache）；共享盘哈希核对一致后只重建 `deploy/rfdiffusion2`，新 Pod `rfdiffusion2-6dbdfc6dcc-gp9wv` 冷启动，原请求复测批次 `1CiMisXwdMGy6ezWiXVU4z` succeeded（1/1，约 71.9 秒，error_code=0，S3 非空）。旧 Pod `rfdiffusion2-544bb66bd5-2ttmx` 未重建时会继续报 `OSError: [Errno 30] Read-only file system: '.cache'`（日志在 worker 容器 stdout）。
- EvoDiff：rootfs 补 `biotite/biotraj` 后通过（`1CiMhQDaSpbms6zj8pLdRz` succeeded）。

## 切流收尾

生产切流后按本次验收范围检查稳定入口（路由、目录、运行实例、队列）。确认旧版本和临时候选已无活动路由、队列消费或未完成任务后，停掉本次退出服务的旧 Pod 和临时候选工作负载。需要回滚时保留已脱敏的旧模板、镜像引用和恢复命令。逐模型核对最终 Pod 数与 MIG 占用，把清理结果同步到生产快照和交接记录。

## 验收判据

关键模型产物校验（完整列表见 [references/preview.md](references/preview.md)）：

- FreeSASA：`score / structure / .pdb`，每项 `sasa.json` 必须可解析。
- Chai-1：`fold / fasta / .fasta`，H200 18 GB MIG，输出 `pred.model_idx_0.cif` 和 `scores.model_idx_0.npz`。
- MolProbity：`score / pdb / .pdb`，验证 `validation.json`、`probe_count.txt`、`probe_dots.kin`、`reduced.pdb`。
- PyRosetta：`score / pdb / .pdb`，验证 `scores.json`。
- 每个 ZIP：检查 `manifest.json`、各项完成状态、产物个数、CRC 以及 Range 206。把 batch ID 和验收结果落到发布记录。

## Common Pitfalls

1. 挂载父目录会使容器路径多一层 `scp-data`；卷名和 volumeMount 名必须相同。
2. Chai-1 需 `CHAI_DOWNLOADS_DIR=/scp-data/node1/chai-1-model-cache`；未设置时库会在只读 GPFS 的 site-packages 下写 `downloads`/锁文件，实际折叠失败。保留只读挂载，用 `MPLCONFIGDIR=/tmp` 避免 Matplotlib 在共享 rootfs 下写缓存。
3. CPU 模型默认 Pod 网络报 CNI bridge 缺失 → 用 hostNetwork。探针用 Unix socket，避免 Worker 共用宿主机网络时端口冲突。
4. 滚动更新因额外 71 GB 分片不足而 Pending → 用无 surge 策略。
5. 避免 `kubectl apply` 给 Secret 附加明文 stringData 的 last-applied 注解。
6. 多文件批次：每组每字段恰好一个文件，缺件、重复字段、未知字段在批次入队前拒绝。
7. IgFold 需显式 `ANTIBERTY_WEIGHTS_DIR=/opt/igfold/antiberty`；tFold 通过 `TORCH_HOME=/opt/tfold/torch` 使用导出权重。
8. ESMFold2 的 18 GB MIG 在容器内只报 16 GiB，原精度模型加载失败 → BF16 + CUDA autocast（峰值 13.43 GiB）；2048 残基在注意力分配阶段仍触发 CUDA allocator/NVML 错误，需回 71 GB。
9. ColabFold 交付 adapter 的常驻入口按 Click 调用，随镜像版本用 argparse，冒烟报 TypeError → 保留按需模式。
10. Boltz2 按需路径需 wrapper 关闭 MIG 不支持的融合内核。
11. **模型侧更新 adapter/镜像后必须同步更新 Deployment 的 `verify-release` init 容器**：带 `verify-release` init 的模型（如 openfold3、esmfold2-nvidia、evodiff），其 args 依次为 `<model> <image-digest> <adapter-sha256> <worker-sha256>`。`models.json` 中模型镜像 digest 更新（如 EvoDiff 新镜像 `sha256:ad0dd1c5…`）后若不同步 args[1]，重启即 `RuntimeError: release mismatch: metadata`（Init:CrashLoopBackOff）；adapter 变更则需同步 args[2]，否则报 `release mismatch: adapter`。按实际变更字段用 `kubectl patch deploy <m> -n test --type json -p '[{"op":"replace","path":"/spec/template/spec/initContainers/0/args/<1|2>","value":"<新值>"}]'` 更新，再 rollout。其余不带该 init 的模型直接 rollout restart 即可。
12. **共享盘修复不重建 Pod 不会生效**：即使 `/scp-data/moqi` 哈希已更新，旧 Worker 进程仍可能持有旧模块缓存；必须只重建目标 Deployment 并冷启动复测（RFdiffusion2 的 `.cache` 只读修复即为此类，未重建的旧 Pod 继续报 OSError；重建新 Pod 后原请求 1CiMisXwdMGy6ezWiXVU4z 通过）。

## Verification Checklist

- [ ] 模型 ID、adapter、输入字段、后缀与 `models.json` 一致
- [ ] launcher 镜像摘要/入口核对，GPFS `scp-data` 只读挂载可读
- [ ] `--check` 和 `--smoke` 通过，MIG 分片显式申请，探针 `live|ready` 正常
- [ ] 三处入口（Hub / ModelInstance / 用户授权）配置完整
- [ ] 用户 token 全链实测通过（提交→消费→完成→ZIP 下载→产物校验）
- [ ] 迁移时旧 pod template/strategy 已备份，回滚材料就位
- [ ] 收尾后旧 Pod 已停、无活动路由/队列消费/未完成任务
- [ ] 生产快照与交接记录已更新

## References

- [references/platform-env.md](references/platform-env.md)：环境连接速查（入口、SSH、kubeconfig、broker、registry、MIG 分片、回滚材料路径）。操作前读并复核现场。
- [references/preview.md](references/preview.md)：已验证配置与故障细节（镜像/GPFS、Hub/平台页、验收判据、GPU 冒烟、多文件批次、生产发布、共享 Worker）。
