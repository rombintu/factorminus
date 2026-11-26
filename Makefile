.PHONY: lint test demo docker live

lint:
	uv run ruff check
	uv run ruff format --check

test:
	uv run pytest -q

demo:
	uv run fm demo

docker:
	docker build -t factorminus .
	docker run --rm factorminus fm demo

# Настоящие T-Bank и ISS: нужен токен и data/fm.sqlite. В CI не запускается.
live:
	uv run fm check
	uv run pytest -m live
	uv run pytest -m realdata
