.PHONY: lint test demo docker live demo-ai up down serve bundle data
SHELL := /bin/bash
.SHELLFLAGS := -o pipefail -c  # код выхода fm demo не теряется в конвейере

lint:
	uv run ruff check
	uv run ruff format --check

test:
	uv run pytest -q

demo:
	uv run fm demo

# Вывод проверяется: первая плашка первого демо-портфеля — duplicate.
docker:
	docker build -t factorminus .
	docker run --rm factorminus fm demo | tee /dev/stderr | awk '/^== /{n++} n==1' | grep -q '→ duplicate'

# Показ: API и страница на http://localhost:8000. Без базы — синтетика и правила,
# после make data или с распакованным fm-data.tar.gz — реальные бумаги. Образ собирается при первом запуске.
up:
	mkdir -p data
	docker compose up -d
	@echo "http://localhost:8000"

down:
	docker compose down

serve:
	uv run fm serve

# Реальная база data/fm.sqlite (~2 мин): бумаги и цены из T-Invest MCP по токену из .env,
# веса IMOEX из ISS. В git база не идёт: правила MCP запрещают раздавать полученные данные.
data:
	uv run fm check
	uv run fm ingest
	uv run fm weights

# Архив для другого ноутбука: база, головы laya и веса модели. Распаковать в корень клона.
bundle:
	uv run python scripts/bundle.py fm-data.tar.gz

# Настоящие T-Bank и ISS: нужен токен и data/fm.sqlite. В CI не запускается.
live:
	uv run fm check
	uv run pytest -m live
	uv run pytest -m realdata

# ИИ-судья локально: laya с обученными головами из пакета, демо на реальной базе.
demo-ai:
	uv sync --extra ml
	uv run fm demo --real
