# Docker 客户实例管理

每个客户使用独立的 Compose 项目、回环端口和运行目录。运行目录保存该客户的配置、SQLite、图片、日志和飞书 Profile。每份规则文件只配置所属客户。

## 咸鱼客户 3 步开户操作说明

首次使用时，请在可信的运维电脑或服务器安装 uv、Docker 和 Compose 插件。准备好本地交付镜像 `msg-forwarder:local`，或让管理员登录私有镜像仓库并提供可信的完整镜像地址。Windows 使用 Docker Desktop 的 Linux 容器模式。请勿把密码填入镜像地址。

1. **打开总控台**。Windows 双击仓库根目录的 [start_fleet_admin.bat](../../start_fleet_admin.bat)，保留启动窗口。Ubuntu 在仓库根目录运行 [scripts/start_fleet_admin.sh](../../scripts/start_fleet_admin.sh)，记录显示的 PID 和日志位置。访问 [本机总控台](http://127.0.0.1:8700/)，确认 Docker 已连接。如需更换镜像，点击顶部「默认镜像」，填入地址并点「保存默认镜像」，只影响新客户。
2. **新增客户**。点击左侧「新增客户」，输入客户标识或备注名，例如「张三商贸」，点击「创建并启动」。系统从 8765 起分配空闲端口，创建独立目录并启动。新客户会自动选中。
3. **配置转发**。等待右侧转发总台就绪，扫码登录飞书账号，新建线路并点「保存并热重载」。切换客户前请先保存编辑。需要同时操作多个客户时，用「独立打开」在新标签页工作。仅完成开户时实例可以处于待机状态。

远程管理时先由管理员设置 SSH 回环转发。假设客户卡片显示 8766，在操作电脑执行 `ssh -NT -L 127.0.0.1:8700:127.0.0.1:8700 -L 127.0.0.1:8766:127.0.0.1:8766 operator@host`。将两处 8766 改成实际客户端口，替换账号和主机。首次仅转发 8700 即可开户，随后单独补充客户端口隧道。不要把总控台开放到公网。能访问管理端口的本机进程拥有实例管理能力。

从旧版升级时，重新启动宿主机 Fleet Admin，并按下方「日常运维」构建镜像、逐个更新已有实例。旧版客户镜像会拒绝嵌入，升级前可用「独立打开」。默认仅信任 8700 端口。若使用不同的本机转发端口，须在客户容器的进程环境中设置 `FWD_FLEET_EMBED_PORT`，该变量不会改变宿主机监听端口。

### 日常维护与恢复

- 用客户名或端口搜索卡片。选中客户后，在右侧点击「停止」或「启动」。重启和停止会中断转发，业务客户的启用状态保持不变。关闭总控台不会关停客户容器。Windows 可按 Ctrl+C 退出，Ubuntu 使用 `kill -TERM <启动时显示的 PID>`。
- 「更新镜像」仅操作所选客户。先备份客户数据，再输入目标镜像和版本。建议使用带独立版本的标签。升级失败时对照当前镜像和配置，确认数据兼容后可再次选择原版本。配置备份不包含业务数据。
- 「删除实例」时请核对客户名称、端口和数据目录。两种删除方式都需输入弹窗展示的客户名称。默认保留数据，移除登记文件及其备份，原目录仍在 `deploy/docker/clients/runtime/`。同名开户不会接管原目录。只有确认不再需要全部配置、会话、日志和记录时，才勾选「同时清除客户数据」。清理失败时先核实实际保留内容，切勿直接删除父目录。
- 若提示 Docker 未连接，请启动本机引擎并检查当前账号的 Docker 权限，随后刷新。若已登记但启动失败，请核对端口、镜像和目录权限，在原卡片重试。Windows 主机应确认共享目录能满足镜像初始化的属主和权限检查。若同名目录已保留，需另取标识或交管理员核实留存目录。
- `deploy/docker/clients/` 为私有目录，须限制本机访问。迁移或备份时同时保留客户环境文件、运行目录和默认镜像配置。原有 `deploy/docker/.env` 单实例不自动导入。

## 单客户手动部署

以下命令从仓库根目录在 Linux 宿主机上执行。生产使用 Docker Engine 28 或更新版本及 Docker Compose 插件。旧版 Docker 的回环端口发布可能被同一二层网络的其他主机访问。[Docker 端口发布文档](https://docs.docker.com/engine/network/port-publishing/)

## 构建镜像

```bash
docker build -t msg-forwarder:local .
```

镜像以 `fwd` 用户运行，默认 UID 和 GID 均为 `10001`。如需适配已有私有目录的属主，可在构建时传入 `--build-arg FWD_UID=12345 --build-arg FWD_GID=12345`。Playwright Chromium 和中文字体随镜像构建。

### 国内服务器加速构建

将下列 `registry-mirrors` 字段合并到宿主机的 `/etc/docker/daemon.json`，把示例地址替换为云厂商或运维团队为该实例提供的 Docker Hub 加速地址。这个设置用于拉取 Python 基础镜像。[Docker 镜像加速文档](https://docs.docker.com/docker-hub/image-library/mirror/)

```json
{
  "registry-mirrors": ["https://your-mirror-id.mirror.aliyuncs.com"]
}
```

校验配置并在维护窗口重启 Docker，然后在仓库根目录构建。

```bash
sudo dockerd --validate --config-file /etc/docker/daemon.json
sudo systemctl restart docker

docker build \
  --build-arg APT_MIRROR=mirrors.ustc.edu.cn \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright \
  -t msg-forwarder:local .
```

三个构建参数可独立设置，省略的下载项使用各自的官方源。`APT_MIRROR` 填域名，可按服务器网络选择中科大镜像或 `mirrors.aliyun.com`。PyPI 镜像须提供 `/simple` 索引和同级 `/packages/` 文件路径，供锁定的包文件使用。Playwright 镜像须包含当前锁定版本所需的 Chromium、Headless Shell 和 FFmpeg 文件。[Playwright 下载文档](https://playwright.dev/python/docs/browsers#download-from-artifact-repository)

## 三步启动

1. 使用 `docker pull` 拉取交付镜像，或使用 `docker load -i msg-forwarder.tar` 导入离线镜像。
2. 复制 `deploy/docker/.env.example` 为 `deploy/docker/.env`，填写交付镜像的 `FWD_IMAGE`，并为该客户设置独立的 `CLIENT_NAME`、`FWD_RUNTIME_DIR` 和 `FWD_HOST_PORT`。
3. 运行以下命令，然后打开 `http://127.0.0.1:8765/`。如果修改了端口，请使用配置中的端口。

```bash
A=(docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml)
"${A[@]}" up -d
```

初始化服务自动建立权限为 `0700` 的运行目录，并生成权限为 `0600` 的 `config/.env`、`config/rules.yaml` 和 `config/deployment.yaml`。已有文件在初始化时按原样保留。守护进程首次生成并持久化回执密钥，空规则时总台显示「待机就绪」。Compose 的 `.env` 负责容器编排，业务凭据存放在运行目录内的私有配置。

远程运维时，在操作电脑运行 `ssh -NT -L 127.0.0.1:8765:127.0.0.1:8765 operator@host`，再打开本机回环地址。使用自定义端口时，将隧道两端均改为该端口。

## 日常运维

1. 在「运行与规则」点「扫码登录新账号」，用飞书手机端扫码确认。首次成功登录自动建立默认归属。已有账号可在卡片上「重新扫码」或「刷新会话列表」。验证过的账号可同时用于采集和代发。
2. 点「新建转发线路」，选择源会话、目标和过滤条件。源会话请在列表中选择。可按名称或 19 位会话 ID 搜索，并结合类型筛选。目标会话仍可手填 ID。群聊、讨论或话题群、单聊、机器人或助手的分类仅作参考。未识别类型的会话也能选择。列表受当前账号、侧栏筛选、加载速度和扫描上限影响。
3. 添加线路后，核对「有未保存的修改」，点「保存并热重载」，等待成功提示。高级设置涉及环境或完整部署配置时，按总台提示应用或重启。

旧实例只有一个业务归属时自动复用，其他空档案原样保留。多个业务归属或多个空档案无法判定时保留原管理模式。独立冷配置台仍需明确选择归属。

- 更新本地版本时，在仓库根目录运行 `docker build -t msg-forwarder:local .`，备份运行目录后，在 Fleet Admin 对指定实例执行「更新镜像」并使用新构建的标签。单独重启现有容器不会替换镜像。
- 若升级前已有「draft: rejected」死信，先在对应飞书账号核对目标会话草稿及已发送记录。确认未发送且无需保留后再手动清空残稿。恢复后逐条核对死信，避免重复投递。程序不会自动移除来源不明的旧草稿或重放死信。
- 「运行记录」包含会话、投递、告警和日志。CLI 可实时查看容器日志。

共享飞书 Chromium 的默认内存上限为 1536 MiB（`1610612736` bytes），Compose 默认容器内存限额为 `2560m`。已有实例若仍显式设置 `FEISHU_MEMORY_LIMIT_BYTES=800000000`，可在「高级设置 → 环境与告警」清空该项以采用默认值，或设为 `1610612736`，然后保存并重启服务。独立测试实例使用其自己的运行目录和私有配置。

```bash
"${A[@]}" ps
"${A[@]}" logs --tail 100 -f fwd
```

## 新增第二个客户

```bash
cp -n deploy/docker/.env.example deploy/docker/.env.client-b
# 编辑 .env.client-b 并设置以下三项
# CLIENT_NAME=fwd-client-b
# FWD_HOST_PORT=8766
# FWD_RUNTIME_DIR=./runtime-client-b
B=(docker compose --env-file deploy/docker/.env.client-b -f deploy/docker/docker-compose.yml)
"${B[@]}" up -d
```

第二个总台在 `http://127.0.0.1:8766/` 或 `http://localhost:8766/`。相对的 `FWD_RUNTIME_DIR` 以 `docker-compose.yml` 所在目录为基准。

## 隔离测试与重置

测试示例使用项目 `fwd-test`、端口 `8876` 和目录 `deploy/docker/runtime-test`。复制后把 `FWD_IMAGE` 改为待测镜像。

```bash
cp -n deploy/docker/.env.test.example deploy/docker/.env.test
T=(docker compose --env-file deploy/docker/.env.test -f deploy/docker/docker-compose.yml)
"${T[@]}" up -d
"${T[@]}" exec -T fwd python -m fwd.cli.main reset-runtime --yes
"${T[@]}" ps
```

`--yes` 确认永久删除选定实例的规则、凭据和回执密钥、SQLite 历史、日志及扫码登录数据。守护进程排空资源后，以容器内 `fwd` 用户执行清理并重建空白模板。由 Compose 策略拉起容器后，在 `http://127.0.0.1:8876/` 重新开始。执行前核对 Compose 环境文件及运行目录，尤其避免把生产配置用在测试命令中。

## 升级与回滚

先构建带新版本标签的镜像并保留旧镜像。停服后备份整个客户运行目录，再切换该客户的 `FWD_IMAGE`。以下以第一个客户的默认目录为例。

```bash
docker build -t msg-forwarder:release-2 .
"${A[@]}" stop fwd
backup="/var/backups/fwd-client-a-$(date +%Y%m%d-%H%M%S).tar"
sudo sh -c 'umask 077; tar -C "$1" -cpf "$2" .' sh deploy/docker/runtime "$backup"
sed -i 's|^FWD_IMAGE=.*|FWD_IMAGE=msg-forwarder:release-2|' deploy/docker/.env
"${A[@]}" up -d --force-recreate fwd
"${A[@]}" logs --tail 50 fwd
```

若旧版本兼容现有运行数据，将 `FWD_IMAGE` 改回旧标签并重建容器。

```bash
"${A[@]}" stop fwd
sed -i 's|^FWD_IMAGE=.*|FWD_IMAGE=msg-forwarder:local|' deploy/docker/.env
"${A[@]}" up -d --force-recreate fwd
```

若升级带来的数据变更与旧版不兼容，保持停服，将备份解压到新的私有目录，再将 `FWD_RUNTIME_DIR` 指向恢复目录。启用旧快照前核对升级期间的投递记录，防止重复转发。
