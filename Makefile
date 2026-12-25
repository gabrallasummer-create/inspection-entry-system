UV ?= uv
NPM ?= npm
export UV_CACHE_DIR ?= $(CURDIR)/.cache/uv
export npm_config_cache ?= $(CURDIR)/.cache/npm
export NPM

.PHONY: install dev lint test test-e2e frontend-check migrate migration ci
install:
	$(UV) sync --frozen --python 3.11
	cd web && $(NPM) ci --no-audit --no-fund

dev:
	$(UV) run --frozen python -m scripts.dev

lint:
	$(UV) run --frozen ruff check .
	$(UV) run --frozen ruff format --check .
	$(UV) run --frozen mypy

test:
	$(UV) run --frozen pytest -q

test-e2e:
	$(UV) run --frozen pytest -q tests/e2e

frontend-check:
	cd web && $(NPM) run lint && $(NPM) exec tsc -- --noEmit && $(NPM) test && $(NPM) run build

migrate:
	$(UV) run --frozen alembic upgrade head

# Read msg from the environment instead of interpolating untrusted shell text.
migration:
	$(UV) run --frozen python -m scripts.migration

ci: install lint test frontend-check test-e2e migrate

export MIGRATION_MESSAGE = $(msg)
