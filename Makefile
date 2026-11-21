.PHONY: install test lint typecheck format demo-db check

install:
	pip install -e ".[dev]"

test:
	pytest -q

lint:
	ruff check src tests examples
	ruff format --check src tests examples

typecheck:
	mypy

check: lint typecheck test

format:
	ruff format src tests examples
	ruff check --fix src tests examples

demo-db:
	python examples/make_sample_db.py
