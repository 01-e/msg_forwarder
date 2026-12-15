# 从零拉取源码并部署到服务器

这份指南带你在一台新的 Ubuntu 云服务器上部署一个客户的转发服务。完成第 5 阶段时，你能在自己电脑的浏览器里看到「待机就绪」。之后再添加飞书账号和转发线路。

**先分清两个窗口。** 两个窗口都开在自己电脑上，但执行命令的地方不同。

| 文中标记 | 在哪里操作 | 用来做什么 |
| --- | --- | --- |
| 窗口 A · 服务器 | 在本机打开第一个终端，按第 1 阶段登录后使用 | 安装软件、构建镜像、启动和维护服务 |
| 窗口 B · 本机 | 到第 5 阶段再新开一个终端，保留在本机 | 建立访问管理后台的 SSH 隧道 |

每次复制一个命令框，按回车，核对下方的成功提示再继续。看到 `error`、`failed` 或 `Permission denied` 时先停下排查。文中的版本号、机器名和耗时只是示例。

## 1. 准备工作与连接服务器

### 1.1 准备服务器和登录信息

**云厂商控制台**。推荐 Ubuntu 24.04 LTS 或 22.04 LTS，建议 4 核、内存 4 GB 及以上。选一台能联网下载软件的服务器。安全组是云服务器的入站访问规则，本指南只需允许你的公网 IP 连接 SSH（通常为 TCP 22），**不要放行 8765**。

确认实例显示「运行中」，记下公网 IP、登录用户名（例如 `ubuntu`）和登录方式。以下按默认 SSH 端口、有 `sudo` 管理权限的账号演示。若云厂商提供密钥文件，请按控制台说明保存到自己电脑上。

### 1.2 登录并确认系统

**窗口 A · 先在本机执行**。Windows 打开 PowerShell，Mac 打开「终端」。把下方中文替换为实际值，保留 `@`。例如用户名是 `ubuntu`、示例 IP 是 `203.0.113.10`，写法就是 `ssh ubuntu@203.0.113.10`。

```bash
ssh 用户名@服务器公网IP
```

若需指定密钥，改用 `ssh -i "密钥文件的完整路径" 用户名@服务器公网IP`。首次出现 `Are you sure you want to continue connecting (yes/no/[fingerprint])?` 时，先与云控制台或管理员提供的主机指纹核对，一致后输入 `yes` 并回车。提示 `password:` 时输入密码并回车，屏幕不会显示星号。

**登录成功**后会看到类似 `ubuntu@主机名:` 的提示符，结尾通常是 `$` 或 `#`。从现在开始，这个窗口里输入的命令都在服务器上执行。

**窗口 A · 服务器**。确认登录身份和系统版本。

```bash
whoami
grep '^PRETTY_NAME=' /etc/os-release
```

**成功标志**是第一行显示你的用户名，第二行包含 `Ubuntu 22.04` 或 `Ubuntu 24.04`。如果是其他系统，请先核对软件安装方式。

## 2. 安装服务器基础环境（Git 与 Docker）

### 2.1 安装并启动 Docker

**窗口 A · 服务器**。Git 用来下载和更新源码，Docker 用来打包和运行服务，Buildx 负责构建，Compose 负责按项目的配置启动容器。以下命令适用于还没装 Docker 的新机器。`sudo` 表示用管理员权限执行，提示输入密码时填写当前服务器账号的密码。

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates git docker.io docker-buildx docker-compose-v2
sudo systemctl enable --now docker
sudo systemctl is-active docker
```

**成功标志**是软件安装没有报错，最后一行显示 `active`。如果找不到 `docker-compose-v2` 或 `docker-buildx`，在**窗口 A** 启用 Ubuntu 的 `universe` 软件源，再重跑上面整组命令。

```bash
sudo apt-get install -y software-properties-common
sudo add-apt-repository -y universe
```

启用成功会返回命令提示符且无报错。若仍找不到包，检查云厂商镜像是否启用了对应的 `jammy-updates`（22.04）或 `noble-updates`（24.04）。也可按 [Docker 官方 Ubuntu 安装说明](https://docs.docker.com/engine/install/ubuntu/) 安装含 Compose 和 Buildx 插件的完整套件，避免混装两套 Docker 软件包。

### 2.2 让当前账号可以操作 Docker

**窗口 A · 服务器**。如果 `whoami` 显示 `root`，直接去 2.3。普通账号执行下面两行。只给可信管理员加入 `docker` 组，组成员拥有相当于服务器管理员的权限，详见 [Docker 权限说明](https://docs.docker.com/engine/install/linux-postinstall/)。

```bash
sudo usermod -aG docker "$USER"
exit
```

第一行通常没有输出。第二行让你退出服务器，看到 `Connection to ... closed` 或本机提示符就对了。

**窗口 A · 回到本机后**。用第 1 阶段相同的登录命令重连，让新权限生效。

```bash
ssh 用户名@服务器公网IP
```

再次看到服务器提示符即可继续。如果不希望加组，可以跳过加组和重连，后文在服务器上执行的每条 `docker ...` 命令前都加 `sudo`。

### 2.3 检查工具是否可用

**窗口 A · 服务器**。

```bash
git --version
docker --version
docker compose version
docker buildx version
docker version --format '{{.Server.Version}}'
```

**依次核对**。前四行应分别类似 `git version 2.x`、`Docker version 28.x`、`Docker Compose version v2.x` 和 `github.com/docker/buildx ...`，版本可以更高。最后一行是实际运行的 Docker 引擎版本，应为 **28.0.0 或更新版本**。

如果最后一行报 `permission denied`，确认已经退出重连，或改用 `sudo docker version --format '{{.Server.Version}}'`。若引擎低于 28，请先升级。旧版可能允许同一局域网的其他机器访问仅发布到本机的端口，见 [Docker 端口发布说明](https://docs.docker.com/engine/network/port-publishing/)。

## 3. 拉取项目源码并生成配置文件

### 3.1 创建目录并下载源码

**窗口 A · 服务器**。先创建专用目录，只把这个新目录交给当前用户管理。

```bash
sudo mkdir -p /srv
sudo mkdir /srv/msg_forwarder && sudo chown "$(id -u):$(id -g)" /srv/msg_forwarder
cd /srv/msg_forwarder
pwd
```

**成功标志**是没有报错，最后显示 `/srv/msg_forwarder`。若提示 `File exists`，先确认是否已有部署，切勿删除目录重来。更新已有实例请看第 6 阶段。

**窗口 A · 服务器，位于 `/srv/msg_forwarder`**。本指南使用 `codex/unified-forwarding-console` 分支。仓库默认分支 `main` 的启动流程与这里不同，省略 `--branch` 会缺少下面用到的 `init-runtime` 服务。末尾的点表示下载到当前目录。

```bash
git clone --branch codex/unified-forwarding-console https://github.com/01-e/msg_forwarder.git .
git branch --show-current
ls Dockerfile deploy/docker/.env.example deploy/docker/docker-compose.yml
```

**成功标志**是下载完成后显示 `codex/unified-forwarding-console`，并列出全部三个文件。若 GitHub 连接超时，先检查服务器能否访问 GitHub，第 4 阶段的镜像加速只对 Docker 构建生效。

### 3.2 复制配置并检查

**窗口 A · 服务器，项目根目录**。以下复制命令只在全新部署时运行一次。以后更新版本请保留已有的 `deploy/docker/.env`。

```bash
cd /srv/msg_forwarder
cp deploy/docker/.env.example deploy/docker/.env
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml config --services
```

**成功标志**是复制时没有报错，最后列出 `init-runtime` 和 `fwd` 两个服务。此时只是检查配置，还没启动。

**单客户首次部署五行都不用改。** 下面是 [配置模板](.env.example) 的逐行说明。

| 模板原文 | 用途 | 什么时候改 |
| --- | --- | --- |
| `CLIENT_NAME=fwd-client-a` | 这套容器的项目名，便于区分客户 | 同机再部署一套时换个唯一名称 |
| `FWD_IMAGE=msg-forwarder:local` | 要运行的镜像名和标签，冒号后是标签 | 使用其他镜像时修改，须与构建命令的 `-t` 一致 |
| `FWD_HOST_PORT=8765` | 服务器本机访问后台的端口 | 端口被占用或新增客户时改用空闲端口，并同步调整 SSH 隧道的远端端口 |
| `FWD_RUNTIME_DIR=./runtime` | 保存配置、数据库、图片、日志和飞书登录状态的目录 | 换数据盘或新增客户时修改，每个客户独享一个目录。改到空目录会看到新实例 |
| `FWD_MEM_LIMIT=2560m` | 转发容器最多可用的内存，约 2.5 GiB | 确认内存不足且服务器有余量时再调高，给系统和其他进程留出空间 |

`./runtime` 相对于 [docker-compose.yml](docker-compose.yml) 所在目录，实际是 `/srv/msg_forwarder/deploy/docker/runtime`。启动时会自动创建。`deploy/docker/.env` 管理容器，业务凭据则由服务保存在私有运行目录的 `config/.env` 中。不要公开运行目录、上传备份或把凭据写进源码。

## 4. 构建本地 Docker 镜像

镜像是打包好的程序和运行环境。这里的「本地镜像」保存在**服务器**上，自己的电脑无需安装 Docker。国内云服务器直连 Docker Hub 可能超时，建议走 4.1。能稳定访问官方源的服务器可以直接走 4.2。**两条路线选一条**，完成后都做 4.3。

### 4.1 国内服务器加速构建

**窗口 A · 服务器**。先从镜像站下载 Python 基础镜像，再给它加上 [Dockerfile](../../Dockerfile) 第一行指定的名字。仅在你信任该镜像来源时使用。

```bash
cd /srv/msg_forwarder
docker pull docker.m.daocloud.io/library/python:3.12-slim-bookworm
docker tag docker.m.daocloud.io/library/python:3.12-slim-bookworm python:3.12-slim-bookworm
docker image ls python:3.12-slim-bookworm
```

**成功标志**是拉取时显示 `Downloaded newer image` 或 `Image is up to date`。打标签通常没有输出，最后能看到 `python` 和 `3.12-slim-bookworm`。如果拉取失败，先解决镜像站访问问题，或使用 [运维手册里的云厂商加速方案](README.md#国内服务器加速构建)。

**窗口 A · 服务器，项目根目录**。整段一起复制。每行末尾的 `\` 表示命令还没结束，后面别加空格。最后的 `.` 指定构建所需文件位于当前目录。

```bash
docker build --progress=plain \
  --build-arg APT_MIRROR=mirrors.ustc.edu.cn \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright \
  -t msg-forwarder:local .
```

三个参数依次加速系统软件包、Python 依赖、Playwright 浏览器下载。`APT_MIRROR` 只填域名。镜像站可能暂时不可用或缺少对应版本的文件，若某一步下载失败，可以去掉对应的整行 `--build-arg` 后重试。若卡在 `load metadata for docker.io/library/python`，检查基础镜像和 Docker Hub 连通性，三个构建参数都不控制这一步。

### 4.2 可直连官方源时构建

**窗口 A · 服务器**。已经在 4.1 构建成功就跳过此框。

```bash
cd /srv/msg_forwarder
docker build --progress=plain -t msg-forwarder:local .
```

### 4.3 确认打包成功

首次构建通常需要几分钟，网络较慢时可能更久。上述任一路线看到类似 `naming to docker.io/library/msg-forwarder:local done`，随后命令正常结束，即表示打包成功。不同版本的输出略有差异，可在**窗口 A · 服务器**再确认一次。

```bash
docker image inspect msg-forwarder:local --format '{{.Id}}'
```

**成功标志**是输出一串以 `sha256:` 开头的镜像 ID。如果本次构建报错，即使查到同名旧镜像也要先处理错误。

## 5. 启动服务并在自己电脑上打开管理后台

### 5.1 启动容器

**窗口 A · 服务器**。`-d` 表示在后台运行，退出 SSH 后服务仍会运行。

```bash
cd /srv/msg_forwarder
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml up -d
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml ps -a
docker ps
```

**成功时会看到两种状态**。

- `init-runtime` 只负责初始化目录和配置，`ps -a` 显示 `Exited (0)` 表示正常完成。它不会一直出现在 `docker ps` 中。
- `fwd` 才是常驻服务。`docker ps` 中对应行应显示 `Up` 和 `127.0.0.1:8765->8765/tcp`。记下最右边 `NAMES` 列的容器名，默认通常为 `fwd-client-a-fwd-1`。

### 5.2 看最近 50 行日志

**窗口 A · 服务器**。容器名不同时把下方名称换成刚才看到的名字。

```bash
docker logs --tail 50 fwd-client-a-fwd-1
```

首次启动时看到 `Local console http://127.0.0.1:8765/` 表示管理后台已开始监听。若日志已滚过这行，继续用浏览器确认。若服务反复 `Restarting`、初始化退出码非零或看见 `Local console could not start`，在**窗口 A · 项目根目录**查两个服务的日志。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml logs --tail 50 init-runtime fwd
```

能看到带服务名前缀的日志即可定位出错环节。修复后重跑 5.1，确认初始化成功且 `fwd` 持续为 `Up`，再继续。

### 5.3 在自己电脑上建立 SSH 隧道

**不要在云安全组里向公网开放 8765，也不要把端口映射改成 `0.0.0.0`。** Compose 只把后台发布在服务器自己的 `127.0.0.1:8765`。`127.0.0.1` 在哪台机器上使用，就指哪台机器自己。通过 SSH 隧道，自己电脑上发往 8765 的请求会被安全地转到服务器本机的 8765。

**窗口 B · 本机**。保留窗口 A，另开一个 Windows PowerShell 或 Mac 终端。直接在新窗口执行下面的命令，用户名和公网 IP 与第 1 阶段一致。若之前用了 `-i "密钥文件的完整路径"`，这次也把它加在 `ssh` 后面。

```bash
ssh -N -L 8765:127.0.0.1:8765 用户名@服务器公网IP
```

`-N` 表示只建立连接，`-L` 后的第一个 `8765` 是自己电脑的端口，末尾的 `8765` 对应服务器的 `FWD_HOST_PORT`。上面使用 SSH 默认的本机绑定。如果改过 SSH 的 `GatewayPorts` 设置或不确定，请使用下面明确限定本机地址的写法，**二选一**。

```bash
ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 用户名@服务器公网IP
```

**正常现象**是完成身份验证后窗口安静地停住，没有新的命令提示符，也没有报错。**保持窗口 B 开着**。若提示 `Address already in use`，先检查是否已经开了一个隧道。若本机端口确实被占用，可以在窗口 B 改用以下命令，浏览器也改开 `http://127.0.0.1:18765/`。

```bash
ssh -N -L 127.0.0.1:18765:127.0.0.1:8765 用户名@服务器公网IP
```

### 5.4 打开管理后台

**自己电脑的浏览器**。新开一个标签页，把 `http://127.0.0.1:8765/` 复制到地址栏并按回车。请保留开头的 `http://`，直接从其他网站点击链接进入可能被后台的跨站访问检查拦截。若打不开，先看窗口 B 是否还连着，再回窗口 A 核对 5.1 和 5.2。

**部署成功**时，新实例的「运行与规则」页面显示「待机就绪」。此时还没有转发线路。准备好后可点「扫码登录新账号」，建立或选择归属客户，点「刷新群列表」，选好源群和目标后再「保存并热重载」。详细操作见 [Docker 运维手册](README.md#日常运维)。

用完后在窗口 B 按 `Ctrl+C` 即可断开隧道，服务器上的服务继续运行。下次访问只需重做 5.3 和 5.4。

## 6. 日常运维与代码更新

以下四张命令卡都在**窗口 A · 服务器**使用。若已关闭窗口 A，先按第 1 阶段登录。每张卡都从进入项目目录开始，可单独使用。

### 卡片 1 · 查看实时日志

```bash
cd /srv/msg_forwarder
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml logs --tail 50 -f fwd
```

先显示最近的日志，然后等待新日志。没有新消息时窗口可能保持安静。按 `Ctrl+C` 返回提示符，服务会继续运行。

### 卡片 2 · 重启服务

```bash
cd /srv/msg_forwarder
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml restart fwd
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml ps
```

看到 `fwd` 回到 `Up`，稍等几秒刷新后台即可。重启只重新运行原容器。若要切换到新镜像，请用卡片 4。

### 卡片 3 · 停止服务

```bash
cd /srv/msg_forwarder
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml stop fwd
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml ps -a
```

看到 `fwd` 显示 `Exited` 就已停止。后台和转发会一起暂停，运行目录仍保留。需要恢复时重做 5.1，确认 `fwd` 回到 `Up`。

### 卡片 4 · 拉取新代码并更新版本

以下按单客户默认配置演示。选一个允许短暂停服的时间，先在旧服务运行时完成下载和构建。**不要重新复制 `.env`，不要删除 `runtime`。**

**① 窗口 A · 服务器，检查当前分支和工作区。**

```bash
cd /srv/msg_forwarder
git branch --show-current
git status --short
```

第一条 Git 命令应显示 `codex/unified-forwarding-console`，第二条应没有输出。若分支不符或列出了改动，先核对本地文件，不要强行覆盖。

**② 窗口 A · 服务器，保留旧镜像并拉取代码。**

```bash
docker tag msg-forwarder:local msg-forwarder:before-update
git pull --ff-only
```

打标签成功时通常没有输出。看到 `Fast-forward` 表示已拉取更新。若显示 `Already up to date.` 且当前服务已是这个版本，本次无需再更新。若拉取失败就停在这一步。

**③ 窗口 A · 服务器，重新构建。** 国内服务器使用下面整段。若上次使用官方源，改为执行 4.2 的命令。

```bash
docker build --progress=plain \
  --build-arg APT_MIRROR=mirrors.ustc.edu.cn \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright \
  -t msg-forwarder:local .
```

按 4.3 确认构建成功再停服。若构建失败，原容器仍在运行。

**④ 窗口 A · 服务器，停服并备份默认运行目录。** 如果改过 `FWD_RUNTIME_DIR`，先把下方的 `deploy/docker/runtime` 换成实际目录。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml stop fwd
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml ps -a
```

等 `fwd` 显示 `Exited`，再在**窗口 A · 服务器**执行下方备份命令，避免备份期间数据库仍有写入。

```bash
sudo mkdir -p /var/backups
backup="/var/backups/fwd-client-a-$(date +%Y%m%d-%H%M%S).tar"
sudo sh -c 'umask 077; tar -C "$1" -cpf "$2" .' sh deploy/docker/runtime "$backup" && sudo ls -lh "$backup"
```

看到带时间戳的非空 `.tar` 文件，记下完整路径。备份包含账号登录状态和密钥，请妥善保管。若备份失败，先在窗口 A 执行 `docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml start fwd` 恢复原容器，确认状态回到 `Up` 后再排查。

**⑤ 窗口 A · 服务器，应用新镜像并复查。**

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml up -d
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml ps -a
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml logs --tail 50 fwd
```

确认 `init-runtime` 为 `Exited (0)`、`fwd` 为 `Up`，日志没有反复报错。按 5.3 和 5.4 打开后台，核对原有客户和线路仍在。若更新异常，保留备份和旧镜像 `msg-forwarder:before-update`，按 [升级与回滚说明](README.md#升级与回滚) 核对数据兼容性后再回退。
