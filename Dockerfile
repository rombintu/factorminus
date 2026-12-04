FROM python:3.12-slim
# ML=1 (по умолчанию) — образ с laya и torch для ИИ-судьи; ML=0 — образ без них,
# только правила: меньше и собирается без тяжёлых пакетов. Веса модели в оба образа
# не входят — они в монтируемой data/ (см. README).
ARG ML=1
ENV UV_COMPILE_BYTECODE=1 UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never PATH="/app/.venv/bin:$PATH" \
    HF_HOME=/app/data/hf
WORKDIR /app
# uv подключается только на время сборки и в образ не попадает.
# Слой зависимостей пересобирается только при смене pyproject.toml или uv.lock.
# laya и torch (только CPU) ставятся при ML=1; обученные головы — в пакете. База и веса
# модели — в смонтированной data/: из архива fm-data (без сети) или скачанные при первом запуске в data/hf.
COPY pyproject.toml uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.9,source=/uv,target=/bin/uv \
    uv sync --frozen --no-dev $(case "$ML" in 1) echo --extra ml;; esac) --no-install-project
COPY src ./src
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.9,source=/uv,target=/bin/uv \
    uv sync --frozen --no-dev $(case "$ML" in 1) echo --extra ml;; esac) --no-editable \
    && useradd --create-home --uid 1000 app && mkdir data && chown app data
USER app
EXPOSE 8000
CMD ["fm", "serve", "--host", "0.0.0.0", "--port", "8000"]
