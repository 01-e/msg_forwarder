# Docker 单客户部署

每个客户使用独立的 Compose 项目、回环端口和运行目录。运行目录保存该客户的配置、SQLite、图片、日志和飞书 Profile。每份规则文件只配置所属客户。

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

- 在「运行与规则」中新增客户。点「扫码登录新账号」并选择归属客户，也可在扫码时同时建立客户。验证过的飞书账号可同时用于采集和代发。
- 从账号卡片或线路向导点击「刷新群列表」。总台显示最近刷新时间及可核验的会话数量。在线排查时可按群名或 19 位飞书会话 ID 搜索。会话类型标为未确认。
- 新建或编辑线路，选择源群、目标和过滤条件，再点「保存并热重载」。新配置在同一容器中生效。账号卡片的「重新扫码」可恢复对应 Profile。若使用「高级设置」直接改环境或完整部署配置，按总台提示应用或重启。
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
