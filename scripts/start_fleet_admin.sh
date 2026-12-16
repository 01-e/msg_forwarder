#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")/.."
command -v uv >/dev/null || { echo '未找到 uv，请先安装 uv。' >&2; exit 1; }
docker compose version >/dev/null 2>&1 || echo '未找到 Docker Compose，请安装后刷新页面。' >&2
python=$(uv run --locked python -c 'import sys; sys.stdout.write(sys.executable)')
dir=deploy/docker/clients
[[ ! -L "$dir" ]] || { echo '客户目录不能是符号链接。' >&2; exit 1; }
mkdir -p -- "$dir"
log=$(mktemp "$PWD/$dir/fleet-XXXXXXXX.log")
nohup "$python" -u -m fwd.cli.fleet_admin </dev/null >"$log" 2>&1 &
pid=$!
for ((i=0; i<150; i++)); do
    kill -0 "$pid" 2>/dev/null || break
    if grep -q 'fleet_ready' "$log"; then
        printf '总控台已启动  http://127.0.0.1:8700/\nPID  %s\n日志  %s\n' "$pid" "$log"
        exit 0
    fi
    sleep 0.2
done
printf '未确认总控台启动，请检查端口 8700 和日志 %s（PID %s）。\n' "$log" "$pid" >&2
exit 1
