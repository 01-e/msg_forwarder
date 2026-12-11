FROM ghcr.io/astral-sh/uv:0.13.0 AS uv
FROM python:3.12-slim-bookworm

ARG FWD_UID=10001
ARG FWD_GID=10001

COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates fonts-wqy-zenhei libatomic1 locales tzdata \
    && sed -i 's/^# *zh_CN.UTF-8 UTF-8/zh_CN.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen zh_CN.UTF-8 \
    && ln -snf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo Asia/Shanghai > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

ENV LANG=zh_CN.UTF-8 \
    TZ=Asia/Shanghai \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers \
    UV_PROJECT_ENVIRONMENT=/opt/fwd-venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1 \
    PATH=/opt/fwd-venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project \
    && DEBIAN_FRONTEND=noninteractive python -m playwright install --with-deps chromium \
    && chmod -R a+rX "$PLAYWRIGHT_BROWSERS_PATH" \
    && rm -rf /var/lib/apt/lists/*

COPY src/ ./src/
COPY scripts/deploy.sh ./scripts/deploy.sh
COPY .env.example rules.yaml.example ./
RUN sed -i 's/\r$//' scripts/deploy.sh \
    && uv sync --locked --no-dev --no-editable \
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
CMD ["python", "-m", "fwd.cli.main", "run", "--console"]
