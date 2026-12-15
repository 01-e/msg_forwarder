#!/usr/bin/env bash
# Initialize an Ubuntu systemd host from its checkout at /srv/msg_forwarder.
set -euo pipefail

if [[ ${1:-} == --init-runtime ]]; then
    project=$2
    runtime=$3
    uid=$(id -u fwd)
    for dir in "$runtime" "$runtime"/{config,data,logs,profiles}; do
        if [[ -L "$dir" || ( -e "$dir" && ! -d "$dir" ) ]]; then
            echo "运行路径须为普通目录: $dir" >&2
            exit 1
        fi
        if [[ ! -d "$dir" ]]; then
            install -d -m 0700 -o fwd -g fwd "$dir"
        elif [[ $(stat -c '%u:%a' "$dir") != "$uid:700" ]]; then
            if [[ -n $(find "$dir" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
                echo "已有运行目录须归 fwd 所有且权限为 0700: $dir" >&2
                exit 1
            fi
            chown fwd:fwd -- "$dir"
            chmod 0700 -- "$dir"
        fi
    done
    exec runuser -u fwd -g fwd -- bash "$project/scripts/deploy.sh" --init-config "$project" "$runtime/config"
fi

# This branch runs as the service account, including on first installation.
if [[ ${1:-} == --init-config ]]; then
    shift
    umask 077
    cd "$2"
    seed() {
        local dest=$1 src=$2
        if [[ -L "$dest" || ( -e "$dest" && ! -f "$dest" ) ]]; then
            echo "配置须为普通文件: $dest" >&2; return 1
        fi
        [[ ! -e "$dest" ]] || return 0
        temp=$(mktemp "./.${dest}.XXXXXX")
        cat "$src" > "$temp"
        ln -T "$temp" "$dest" || [[ -f "$dest" && ! -L "$dest" ]]
        rm -f -- "$temp"
        temp=''
    }
    temp=''
    trap 'if [[ -n "$temp" ]]; then rm -f -- "$temp"; fi' EXIT
    seed .env "$1/.env.example"
    seed rules.yaml "$1/rules.yaml.example"
    seed deployment.yaml <(echo '{}')
    exit 0
fi

project=/srv/msg_forwarder
runtime=/srv/fwd_runtime
service=/etc/systemd/system/fwd.service
venv="$project/.venv"
fail() { echo "$*" >&2; exit 1; }

[[ $EUID == 0 ]] || fail "请使用 sudo bash scripts/deploy.sh"
[[ $(cd "$(dirname "$0")/.." && pwd -P) == "$project" ]] ||
    fail "请将此版本的仓库放在 $project 后运行 scripts/deploy.sh"
[[ -d /run/systemd/system ]] || fail "此脚本需要由 systemd 启动的 Ubuntu 主机"

export DEBIAN_FRONTEND=noninteractive
umask 022
apt-get update
apt-get install -y python3 python3-venv ca-certificates
python=python3
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    # Some Ubuntu releases have a newer interpreter alongside their system Python.
    for version in python3.12 python3.11; do
        if apt-cache show "$version-venv" >/dev/null 2>&1; then
            apt-get install -y "$version" "$version-venv"
            python="$version"
            break
        fi
    done
fi
"$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || fail "需要 Python 3.11+ 及其 venv 包"
if [[ ! -x "$venv/bin/python" ]]; then "$python" -m venv "$venv"; fi
"$venv/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || fail ".venv 需要 Python 3.11+"
if ! "$venv/bin/python" -m pip --version >/dev/null 2>&1; then "$venv/bin/python" -m ensurepip; fi
"$venv/bin/python" -m pip install -e "$project"

getent group fwd >/dev/null || groupadd --system fwd
id -u fwd >/dev/null 2>&1 || useradd --system --gid fwd --home-dir "$runtime" --shell /usr/sbin/nologin fwd
for dir in "$runtime" "$runtime"/{config,data,logs,profiles,browsers}; do
    [[ ! -L "$dir" ]] || fail "运行目录不能是符号链接: $dir"
    install -d -m 0700 -o fwd -g fwd "$dir"
done

"$venv/bin/playwright" install-deps chromium
runuser -u fwd -g fwd -- env HOME="$runtime" PLAYWRIGHT_BROWSERS_PATH="$runtime/browsers" \
    "$venv/bin/playwright" install chromium

# Publish complete owner-only files without overwriting another initializer or an operator's edits.
runuser -u fwd -g fwd -- bash "$project/scripts/deploy.sh" --init-config "$project" "$runtime/config"

if [[ ! -e "$service" ]]; then
    install -m 0644 "$project/deploy/fwd.service.example" "$service"
elif ! cmp -s "$project/deploy/fwd.service.example" "$service"; then
    echo "已保留现有 $service，升级时请对照 $project/deploy/fwd.service.example 核对本机定制项。" >&2
fi
systemctl daemon-reload
systemctl enable --now fwd.service
systemctl is-active --quiet fwd.service
echo "服务已启动。配置目录为 $runtime/config，日志为 $runtime/logs/fwd.log。"
