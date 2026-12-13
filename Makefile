.PHONY: install test lint typecheck format demo-db check

install:
	pip install -e ".[dev]"

test:
	pytest -q

lint:
	ruff check src tests examples packaging .github/scripts
	ruff format --check src tests examples packaging .github/scripts

typecheck:
	mypy

check: lint typecheck test

format:
	ruff format src tests examples packaging .github/scripts
	ruff check --fix src tests examples packaging .github/scripts

demo-db:
	python examples/make_sample_db.py
