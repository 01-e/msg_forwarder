# Docker 单客户部署

每个客户使用独立的 Compose 项目、回环端口和运行目录。运行目录保存该客户的配置、SQLite、图片、日志和飞书 Profile。每份规则文件只配置所属客户。

以下命令从仓库根目录在 Linux 宿主机上执行。生产使用 Docker Engine 28 或更新版本及 Docker Compose 插件。旧版 Docker 的回环端口发布可能被同一二层网络的其他主机访问。[Docker 端口发布文档](https://docs.docker.com/engine/network/port-publishing/)

## 构建镜像

```bash
docker build -t msg-forwarder:local .
```

镜像以 `fwd` 用户运行，默认 UID 和 GID 均为 `10001`。如需适配已有目录属主，可传入 `--build-arg FWD_UID=12345 --build-arg FWD_GID=12345`，并在以下建目录命令中使用同一组数字。Playwright Chromium 和中文字体随镜像构建。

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

## 初始化并启动第一个客户

```bash
cp -n deploy/docker/.env.example deploy/docker/.env.client-a
sudo install -d -m 0700 -o 10001 -g 10001 deploy/docker/runtime{,/config,/data,/logs,/profiles}

A=(docker compose --env-file deploy/docker/.env.client-a -f deploy/docker/docker-compose.yml)
"${A[@]}" run --rm -T --no-deps fwd bash /app/scripts/deploy.sh --init-config /app /srv/fwd_runtime/config
"${A[@]}" up -d
"${A[@]}" ps
"${A[@]}" logs --tail 50 fwd
```

初始化生成 `config/.env`、`config/rules.yaml` 和 `config/deployment.yaml`，重复执行会保留已有配置。首次启动自动生成并持久化回执密钥。Compose 的 `.env.client-a` 用于容器编排，业务凭据保存在运行目录下的 `config/.env`。

默认总台地址为 `http://127.0.0.1:8765/`。远程运维可用 SSH 隧道，例如在操作电脑运行 `ssh -NT -L 127.0.0.1:8765:127.0.0.1:8765 operator@host`，再打开本机回环地址。保持每个 Compose 项目的默认独立网络和宿主机回环端口绑定。

初次扫码、选择群或修改账号归属时，先停止该客户的守护进程，再运行冷配置台。完成后按 Ctrl+C 退出临时容器，再启动服务。

```bash
"${A[@]}" stop fwd
"${A[@]}" run --rm --no-deps --service-ports fwd python -m fwd.cli.main config-ui
# 完成配置并退出冷配置台后
"${A[@]}" up -d
```

运行总台接受重启请求后，守护进程排空并应用配置，然后以退出码 `75` 结束。Compose 的 `unless-stopped` 策略负责重新启动容器。

## 新增第二个客户

```bash
cp -n deploy/docker/.env.example deploy/docker/.env.client-b
# 编辑 .env.client-b 并设置以下三项
# CLIENT_NAME=fwd-client-b
# FWD_HOST_PORT=8766
# FWD_RUNTIME_DIR=./runtime-client-b
sudo install -d -m 0700 -o 10001 -g 10001 deploy/docker/runtime-client-b{,/config,/data,/logs,/profiles}

B=(docker compose --env-file deploy/docker/.env.client-b -f deploy/docker/docker-compose.yml)
"${B[@]}" run --rm -T --no-deps fwd bash /app/scripts/deploy.sh --init-config /app /srv/fwd_runtime/config
"${B[@]}" up -d
```

第二个总台在 `http://127.0.0.1:8766/` 或 `http://localhost:8766/`。相对的 `FWD_RUNTIME_DIR` 以 `docker-compose.yml` 所在目录为基准。

## 升级与回滚

先构建带新版本标签的镜像并保留旧镜像。停服后备份整个客户运行目录，再切换该客户的 `FWD_IMAGE`。以下以第一个客户的默认目录为例。

```bash
docker build -t msg-forwarder:release-2 .
"${A[@]}" stop fwd
backup="/var/backups/fwd-client-a-$(date +%Y%m%d-%H%M%S).tar"
sudo sh -c 'umask 077; tar -C "$1" -cpf "$2" .' sh deploy/docker/runtime "$backup"
sed -i 's|^FWD_IMAGE=.*|FWD_IMAGE=msg-forwarder:release-2|' deploy/docker/.env.client-a
"${A[@]}" up -d --force-recreate fwd
"${A[@]}" logs --tail 50 fwd
```

若旧版本兼容现有运行数据，将 `FWD_IMAGE` 改回旧标签并重建容器。

```bash
"${A[@]}" stop fwd
sed -i 's|^FWD_IMAGE=.*|FWD_IMAGE=msg-forwarder:local|' deploy/docker/.env.client-a
"${A[@]}" up -d --force-recreate fwd
```

若升级带来的数据变更与旧版不兼容，保持停服，将备份解压到新的私有目录，再将 `FWD_RUNTIME_DIR` 指向恢复目录。启用旧快照前核对升级期间的投递记录，防止重复转发。
