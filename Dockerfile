FROM python:3.12-slim-bookworm

ARG FWD_UID=10001
ARG FWD_GID=10001
ARG APT_MIRROR=""

RUN if [ -n "$APT_MIRROR" ]; then \
        case "$APT_MIRROR" in *[!A-Za-z0-9.-]*) echo "APT_MIRROR must be a hostname" >&2; exit 2;; esac; \
        sed -i -E "s@://(deb\.debian\.org|security\.debian\.org)/@://${APT_MIRROR}/@g" \
            /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates fonts-wqy-zenhei libatomic1 locales tzdata \
    && sed -i 's/^# *zh_CN.UTF-8 UTF-8/zh_CN.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen zh_CN.UTF-8 \
    && ln -snf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo Asia/Shanghai > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

ARG PIP_INDEX_URL=""
RUN if [ -z "$PIP_INDEX_URL" ]; then unset PIP_INDEX_URL; fi \
    && pip install --no-cache-dir uv==0.13.0

ENV LANG=zh_CN.UTF-8 \
    TZ=Asia/Shanghai \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers \
    UV_PROJECT_ENVIRONMENT=/opt/fwd-venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1 \
    PATH=/opt/fwd-venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock ./
# Keep the locked versions and hashes while routing the build copy to the selected index.
RUN python - <<'PY'
import os
from pathlib import Path

pypi = "https://pypi.org/simple"
index = (os.environ["PIP_INDEX_URL"] or pypi).rstrip("/")
artifact_root = "https://files.pythonhosted.org" if index == pypi else index.removesuffix("/simple")
tuna = "https://pypi.tuna.tsinghua.edu.cn"
path = Path("uv.lock")
lock = path.read_text(encoding="utf-8")
for registry in (pypi, f"{tuna}/simple"):
    lock = lock.replace(f'registry = "{registry}"', f'registry = "{index}"')
for root in ("https://files.pythonhosted.org", tuna):
    lock = lock.replace(f'url = "{root}/packages/', f'url = "{artifact_root}/packages/')
path.write_text(lock, encoding="utf-8")
PY
RUN index="${PIP_INDEX_URL%/}" \
    && UV_DEFAULT_INDEX="${index:-https://pypi.org/simple}" uv sync --locked --no-dev --no-install-project

ARG PLAYWRIGHT_DOWNLOAD_HOST=""
RUN if [ -z "$PLAYWRIGHT_DOWNLOAD_HOST" ]; then unset PLAYWRIGHT_DOWNLOAD_HOST; fi \
    && DEBIAN_FRONTEND=noninteractive python -m playwright install --with-deps chromium \
    && chmod -R a+rX "$PLAYWRIGHT_BROWSERS_PATH" \
    && rm -rf /var/lib/apt/lists/*

COPY src/ ./src/
COPY scripts/deploy.sh ./scripts/deploy.sh
COPY .env.example rules.yaml.example ./
RUN index="${PIP_INDEX_URL%/}" \
    && sed -i 's/\r$//' scripts/deploy.sh \
    && UV_DEFAULT_INDEX="${index:-https://pypi.org/simple}" uv sync --locked --no-dev --no-editable \
    && groupadd --gid "$FWD_GID" fwd \
    && useradd --uid "$FWD_UID" --gid "$FWD_GID" --home-dir /srv/fwd_runtime \
        --no-create-home --shell /usr/sbin/nologin fwd \
    && install -d -m 0700 -o fwd -g fwd /srv/fwd_runtime \
        /srv/fwd_runtime/config /srv/fwd_runtime/data /srv/fwd_runtime/logs /srv/fwd_runtime/profiles

ENV PYTHONPATH=/app/src:/srv/fwd_runtime/config \
    PYTHONUNBUFFERED=1 \
    FWD_CONSOLE_HOST=0.0.0.0 \
    FWD_CONSOLE_RESTART_MODE=docker \
    FWD_LOG_PATH=/srv/fwd_runtime/logs/fwd.log

WORKDIR /srv/fwd_runtime/config
USER fwd:fwd
EXPOSE 8765
ENTRYPOINT ["/bin/sh", "-c", "umask 077; exec \"$@\"", "fwd"]
CMD ["bash", "-c", "bash /app/scripts/deploy.sh --init-config /app /srv/fwd_runtime/config && exec python -m fwd.cli.main run --console"]
