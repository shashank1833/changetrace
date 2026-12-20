.PHONY: install dev-api dev-web test lint typecheck build benchmark docker-up
install:
	python -m pip install -e ".[dev,analysis]"
	cd frontend && npm install

dev-api:
	python -m uvicorn changetrace_api.main:app --app-dir backend/apps/api --reload

dev-web:
	cd frontend && npm run dev

test:
	python -m pytest --cov --cov-report=term-missing

lint:
	python -m ruff check .
	cd frontend && npm run lint

typecheck:
	python -m mypy backend/packages/schemas/changetrace_schemas backend/services backend/workers/analysis backend/apps/api/changetrace_api

build:
	cd frontend && npm run build

benchmark:
	python -m pytest backend/tests/evaluation/test_benchmark.py -m evaluation -vv
	python backend/tests/evaluation/benchmark/run.py
	python backend/tests/evaluation/continuous/run.py

e2e:
	cd frontend && npm run test:e2e

docker-up:
	docker compose up --build
