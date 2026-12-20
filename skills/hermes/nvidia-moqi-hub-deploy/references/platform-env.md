# 环境连接速查（现场可变量）

本文件的值是「已验证」的现场配置。部署/排障前**必须重新核对现场是否变化**，不要当作永久常量。网关/SSH 凭据本身不在本文件，见 `deploy-inference-platform`（同平台）。

## 入口

- 测试：入口 10019 = NVIDIA `test`
- 生产：入口 10018 = NVIDIA `prd`

## 访问与集群

- ECS NVIDIA Worker 管理 kubeconfig：`/root/.kube/kubeconfig-direct`
- ECS 组件管理 kubeconfig：`/etc/rancher/k3s/k3s.yaml`
- 全程显式指定集群及命名空间
- SSH、网关 admin 登录等凭据见 `deploy-inference-platform` 的 Local Access Profile

## 消息与存储

- RabbitMQ broker：`10.12.111.133:5672`（NVIDIA 节点实测可达；直接访问 ECS 主机私网临时端口会超时）
- 队列格式：`hub.dispatch.v1.pull.scientific-models.<id>.inference`
- Worker 通过 Secret 读取：`MOQI_HUB_URL`、`MOQI_WORKER_TOKEN`、`MOQI_AMQP_URL`
- GPFS 共享盘：宿主机 `/mnt/shared-storage-user/scp-data` → 容器 `/scp-data`（只读，卷名和 volumeMount 名一致）
- GPFS 目录：`moqi/<id>` 放 adapter，`env/<id>/rootfs` 放解释器与模型环境，`weights/<id>` 可覆盖导出环境中的权重

## 镜像

- launcher：`registry.h.pjlab.org.cn/ailab-scp/science-env:moqi-model-launcher-v2@sha256:39afcaac3948b85df97d92d4dff146b6ed299065521095818785b12df2d88ba6`（linux/amd64）
- 入口：`/scp-data/moqi/server.sh`（传模型参数走单 Worker，空参数走 sshd 服务入口）

## MIG 分片（H200，以节点实际 allocatable 和已分配用量为准）

- 两台已验证节点各报 `nvidia.com/mig-1g.18gb=49`、`nvidia.com/mig-3g.71gb=2`
- 71 GB 模型（10019 当前）：AF3Score、Mol-1、OpenFold3、ESMFold2；其余已部署模型用 18 GB
- 每个 NVIDIA Worker 的 `resources.limits` 都必须显式选择分片

## 生产与回滚

- 10018 NVIDIA Hub 由 `moqi-nvidia-hub-launcher-production.service` 运行
- 生产快照：仓库 `deploy/prod_snapshot`，`host/moqi-nvidia-launcher-20261211.json` 记录 ECS 目录、Nginx、授权目录和 Worker 回滚位置
- 回滚材料：`/var/lib/moqi/nvidia-shared-workers-20261211`（共享 Worker）、`.../71gb`（四个 71GB 生产入口：`stage-edge-previous.conf` + `previous.env` + `<model>-deployment.json`）
