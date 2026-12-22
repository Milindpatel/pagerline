.PHONY: install lint fmt test up seed

install:
	python -m venv .venv && .venv/bin/pip install -e ".[dev]"

lint:
	.venv/bin/ruff check . && .venv/bin/ruff format --check .

fmt:
	.venv/bin/ruff check --fix . && .venv/bin/ruff format .

test:
	.venv/bin/pytest

up:
	docker compose up --build

seed:
	.venv/bin/pagerline-seed
