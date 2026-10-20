SHELL := bash

.PHONY: check shell lint test secrets fmt public-check

check: shell lint test secrets

shell:
	bash scripts/check-shell.sh

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .

test:
	uv run --locked pytest

secrets:
	gitleaks git --no-banner --redact --log-opts=--all .

fmt:
	uv run --locked ruff check --fix .
	uv run --locked ruff format .

public-check: check
	bash scripts/check-public.sh
	uv run --locked python scripts/personal_values.py --history
