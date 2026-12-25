# 已验证的 NVIDIA 共享盘接入

## 镜像与 GPFS

- 当前试点使用 `registry.h.pjlab.org.cn/ailab-scp/science-env:moqi-model-launcher-v2@sha256:39afcaac3948b85df97d92d4dff146b6ed299065521095818785b12df2d88ba6`，linux/amd64。入口为 `/scp-data/moqi/server.sh`。传模型参数走单 Worker，空参数会走 sshd 服务入口。v2 实测两个 CPU 软件可在同一容器并发执行 `activate.py <id> --isolate --smoke`。实际 GPU 推理及 Hub 批次的验证采用一模型一 Deployment。
- GPFS 目录中 `moqi/<id>` 放 adapter，`env/<id>/rootfs` 放解释器与模型环境，`weights/<id>` 可覆盖导出环境中的权重。启动器允许覆盖失败后回退，因此需核对实际路径或环境变量。卷名和 volumeMount 名必须相同。挂载父目录会使容器路径多一层 `scp-data`。
- Chai-1 使用 `CHAI_DOWNLOADS_DIR=/scp-data/node1/chai-1-model-cache`，这是已验证的共享权重目录。未设置时，库会在链接到只读 GPFS 的 site-packages 下创建 `downloads` 和锁文件。实际折叠失败，即使 adapter import 成功。保留只读挂载，核对缓存完整性，并用 `MPLCONFIGDIR=/tmp` 避免 Matplotlib 在共享 rootfs 下尝试写缓存。
- 两台已验证 H200 节点各报告 `nvidia.com/mig-1g.18gb=49` 和 `nvidia.com/mig-3g.71gb=2`。每个 NVIDIA Worker 的 `resources.limits` 都必须显式选择分片。当前 10019 的 AF3Score、Mol-1、OpenFold3、ESMFold2 使用 71 GB，其他已部署模型使用 18 GB。GPU 分片分配与模型进程是否调用 CUDA 分别核对。分片容量以节点实际 allocatable 和已分配用量为准。
- CPU 模型首次使用默认 Pod 网络时失败，节点报 CNI bridge 缺失。改用 NVIDIA 现有的 hostNetwork 后通过。探针用 Unix socket，可避免 Worker 共用宿主机网络时发生端口冲突。

## Hub 与平台页面

只修改 CPU、内存、MIG、节点或镜像时，更新模型 Worker YAML 并验证 rollout、MQ 消费者与一条推理。模型 ID、MQ 队列、Secret 引用和输入输出契约保持一致时，Hub 登记与授权不需要重配。调度前检查目标节点的可用分片。测试遇到滚动更新因额外 71 GB 分片不足而 Pending 时，使用无 surge 策略。

- 本次使用 ECS 的 `/root/.kube/kubeconfig-direct` 管理 NVIDIA Worker，使用 `/etc/rancher/k3s/k3s.yaml` 管理 ECS 组件。全程显式指定集群及命名空间。
- Worker 通过 Secret 读取 `MOQI_HUB_URL`、`MOQI_WORKER_TOKEN`、`MOQI_AMQP_URL`。队列格式为 `hub.dispatch.v1.pull.scientific-models.<id>.inference`。与正在使用的同名 Worker 并行验收时分隔 vhost、Redis 状态和 S3。新增用户授权使用单模型队列权限。避免 `kubectl apply` 给 Secret 附加明文 stringData 的 last-applied 注解。
- NVIDIA 节点实测可达 `10.12.111.133:5672` 及 DNAT 入口 10019，直接访问 ECS 主机私网临时端口会超时。镜像启动成功但 ready 探针失败时先查 MQ 订阅和网络。S3 反代保留原 Host、路径和签名查询参数。
- `HUB_PULL_CATALOG_ORIGIN` 指向现有 Hub capabilities 上游，合并后的目录供 Hub 页面以及授权服务使用。避免 catalog 上游经同一路由回到自身。已有模型只切换 Worker 时，应保留旧批次查询和产物下载路径。
- 测试 Manager 读取 `moqi-hub-models-green-bb3a1d6` 中的库存。实际 UI 调用带 `namespace=inference-ng`，仍会合并测试库存。使用与模型同名的外部实例，`spec.namespace=test`，使用现有项目 `ai4s-discovery`，在注解记录真实 Deployment。`deploymentName` 不在现场 CRD 的 spec schema 中。平台 API 应返回 `Running` 和正确的 ready/total。
- 用户授权页读取 `/api/v1/hub-access/admin/resources`。目录以 capability 中的 POST operation 构建。Hub 页面已展示而授权页缺失时，核对活动测试 access Deployment 的 catalog origin。推理 token 和管理会话分别验证。
- ECS k3s 当时已达 Pod 数上限。先查 pod 槽位再申请蓝绿候选。不得为容纳预览调整无关生产服务。必要时在现有 10019 转发链路前使用独立的测试代理，保留原上游和回退点。
- 对测试环境常驻交付，固定 Hub 二进制摘要、保留 Redis/S3 数据以及独立 vhost、配置访问凭据与服务重启策略。移除临时鉴权服务。在正式域名、Hub 目录、运行实例和用户授权页复验。

## 验收结果判据

- FreeSASA：`score / structure / .pdb`，每项 `sasa.json` 必须可解析。
- DSSP：`parse / structure / .pdb`，每项 `structure.dssp` 必须包含残基记录。
- Gemmi：`convert / structure / .pdb`，每项 `converted.cif` 必须含 mmCIF atom_site 数据。
- Chai-1：`fold / fasta / .fasta`，使用 H200 18 GB MIG，以短的聚丙氨酸样本验证，输出 `pred.model_idx_0.cif` 和 `scores.model_idx_0.npz`。
- 每个 ZIP 检查 `manifest.json`、各项完成状态、产物个数、CRC 以及 Range 206。把 batch ID 和验收结果落到发布记录。
- MolProbity：`score / pdb / .pdb`，验证 `validation.json`、`probe_count.txt`、`probe_dots.kin` 和 `reduced.pdb`。
- PyRosetta：`score / pdb / .pdb`，验证 `scores.json`。

## GPU 冒烟

- 18 GB MIG 已用短算例验证 Chai-1、ColabFold、IgFold、tFold。IgFold 需要显式设置 `ANTIBERTY_WEIGHTS_DIR=/opt/igfold/antiberty`。tFold 通过 `TORCH_HOME=/opt/tfold/torch` 使用导出的权重。
- 71 GB MIG 已验证 AF3Score、OpenFold3、Mol-1。OpenFold3 将预置参数目录只读挂到 `/root/.openfold3`，将可写缓存指向容器 `/tmp`。Mol-1 的短算例用本地 MSA，避免依赖测试节点无法访问的外部 MSA 服务。通过短算例只证明该输入在对应分片可运行。
- 已在 C550 提供同名服务时，先核对 Hub 绑定和实例列表。独立 Worker 可以用单独的候选配置验证，稳定模型 ID 的路由迁移需要保留原任务查询和下载能力。

## 多文件前缀批次

- 多文件模型在 `batch_input.fields` 中将必需字段映射到可接受的后缀列表。上传对象使用 `<任务名>/<字段>/<文件名>` 作为 `files/` 之后的路径。同一个批次共用一个上传 ID 和 S3 根前缀。每组每字段恰好一个文件，缺件、重复字段、未知字段在批次入队前拒绝。
- Foldseek 使用 `query` 和 `target`，校验 `hits.m8`。US-align 使用 `structure1` 和 `structure2`，校验 `alignment.tsv`。用两个分组验证每组都是独立子任务。单文件模型保持平铺目录和原 API。
- 调用 `deploy/nvidia/submit_batch.py --multi-file`。在 10019 核对同批次重试复用原 ID，缺件返回 400，下载 ZIP 包含全部任务结果。
- 多文件只改变 Hub 组装任务输入的方式。所有模型继续使用既有 RabbitMQ broker、exchange 与队列。NVIDIA 容器主动消费对应模型队列，C550 由原来的 MQ Worker 分发到模型容器。

## 2026-12-11 生产发布与显存常驻

- 10018 的 NVIDIA Hub 由 `moqi-nvidia-hub-launcher-production.service` 运行，12 个 NVIDIA Worker 和生产快照见仓库 `deploy/prod_snapshot`。10019 有 16 个 Ready Worker。两边共用同一个 RabbitMQ broker，按现有 vhost 隔离。
- Chai-1、IgFold 沿用单模型入口，`MOQI_INFER_MODE=resident` 在两环境生效。首次任务懒加载。ESMFold2 在 10019 保留原别名和 71 GB 分片，生产额外副本需要空闲 71 GB 分片。全部四个大分片现已分配给测试 Worker。
- ColabFold 随镜像安装的版本使用 argparse，交付 adapter 的常驻入口按 Click 调用，冒烟报 TypeError，保留按需模式。Boltz2 的按需路径通过 wrapper 关闭 MIG 不支持的融合内核。现有常驻入口直接调用 Python，须先确认等效的 CUDA 参数和 checkpoint 缓存行为。
- 生产快照的 `host/moqi-nvidia-launcher-20261211.json` 记录 ECS 目录、Nginx、授权目录和 Worker 回滚位置。只回退常驻模式时恢复对应 Pod 模板或移除 `MOQI_INFER_MODE`，复查现有队列消费者。
- ESMFold2 的 18 GB MIG 在容器内报告 16 GiB。原精度模型加载失败。BF16 加 CUDA autocast 后，256 残基短任务通过 Hub，测得峰值 13.43 GiB。2,048 残基在注意力层分配阶段仍触发 CUDA allocator/NVML 错误。为保留现有输入范围，测试实例恢复 71 GB，生产未推广 18 GB 候选。

## 生产和测试共享 Worker

此次合并 12 个重复模型，释放 12 个 18 GB MIG 分片。10018 保有 12 个 `prd` 模型 Pod，10019 复用这 12 个 Pod，并单独运行 4 个已用 71 GB 分片的模型。生产和测试 vhost 分别为 `hub-production` 与 `launcher-verify-1210`。同一个 Worker 按 MQ 来源选择自己的 Hub URL 和 token，继续使用来源环境返回的 S3 签名 URL。两个 Hub 仍分别维护授权、状态和对象存储。

仓库中的 `deploy/nvidia/launcher/production/share-workers.py` 更新生产 Pod 模板，`retire-duplicates.py` 在两侧订阅就绪及测试模型队列空闲后更新测试库存并缩容。按摘要命名的 ConfigMap 挂载 Worker 源码。测试凭据通过独立 Secret 只读挂载。两路共用单推理槽，因此会相互排队，并共享 Pod 故障域。回滚材料位于 `/var/lib/moqi/nvidia-shared-workers-20261211`。恢复测试副本并确认队列消费者后，恢复测试库存指向，再应用生产旧模板。

### 71 GB 模型共享

生产 10018 和测试 10019 现均提供 16 个 NVIDIA 模型，科学模型目录均为 41。12 个 18 GB Pod 位于 `prd`，AF3Score、Mol-1、OpenFold3、ESMFold2 的 4 个 71 GB Pod 位于 `test`，每个模型只有一个运行 Pod。两个环境通过同一 RabbitMQ broker 上各自的 vhost 接入，每个 Pod 按任务来源回调对应的 Hub。生产科学模型运行实例指向各自实际工作负载。

生产候选及测试均已完成 4 个模型的批次和 ZIP 验收。正式切流后按本次要求只核对路由、目录和运行实例。临时候选 `moqi-nvidia-71gb-candidate` 已停止，退出服务的旧 `moqi-hub-production/chai-1-pull-v2` Deployment 缩为 0，其 Pod 已退出。

回滚材料位于 ECS 的 `/var/lib/moqi/nvidia-shared-workers-20261211/71gb`。如需撤回四个生产入口，恢复 `stage-edge-previous.conf` 和 `previous.env`，恢复测试 Worker 的 `<model>-deployment.json`，并移除对应的四条生产运行实例。回滚旧 Chai-1 Hub 时先从 0 恢复其 Deployment，再按原 Service 指向切换。

## 模型修复部署记录（2026-12-25）

- RFdiffusion2 只读 `.cache` 修复：`/scp-data/moqi/runtime/sitecustomize.py` sha256 `9be4d66008f9bc2d2d66839d40580a9972aa83650327096a04132d04f34d396e`、`/scp-data/moqi/rfdiffusion2/rfdiffusion2_adapter.py` sha256 `2894c3c7a53da868cedc2246f18db21cd16d2fad1b2c1a24897ba892f5bb12ce`、`/scp-data/moqi/models.json` sha256 `92e8041593e14f919fe2f1c3ba474ae65446c88afa633f6fb638cd12659a2cf6`；`LEGACY_ABSENT`。重建 `test/rfdiffusion2`（备份在 ECS `/tmp/rfdiffusion2-backup-20261225/deploy.yaml`），新 Pod `rfdiffusion2-6dbdfc6dcc-gp9wv`；原失败请求生产复测 `1CiMisXwdMGy6ezWiXVU4z` succeeded，1/1，约 71.9 秒，error_code=0，S3 非空。
- EvoDiff：rootfs 核对 `biotite 1.6.0`、`biotraj 1.2.2` 后重建 `test/evodiff`（备份在 ECS `/tmp/evodiff-backup-20261225/deploy.yaml`）。重建时首次因 `verify-release` args[1] 仍为旧镜像 digest `sha256:bea3ff5a…` 报 `release mismatch: metadata`，按 `models.json` 新 digest `sha256:ad0dd1c5a5aa39e77fe14390f17377f517d02d06c78c7968279c256927453d58` patch 后 rollout 成功；新 Pod `evodiff-5d48d88497-mhv6p`，`activate.py evodiff --run` 实测 Python 3.11.18、biotite 1.6.0、biotraj 1.2.2；原请求复测 `1CiMjizfq8rbcPdfKFcvwL` succeeded，1/1，约 10.22 秒，error_code=0，S3 非空。
