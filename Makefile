.PHONY: setup up down lint typecheck security test clean

setup:
	uv sync --locked
	@if [ -f web/chat-widget/package-lock.json ]; then cd web/chat-widget && npm ci; fi

up:
	docker compose up -d

down:
	docker compose down

lint:
	uv lock --check
	uv run ruff check .
	uv run ruff format --check .
	uv run lint-imports
	actionlint
	@if [ -f web/chat-widget/package.json ]; then cd web/chat-widget && npm run lint; fi

typecheck:
	uv run mypy --strict packages services tests
	@if [ -f web/chat-widget/package.json ]; then cd web/chat-widget && npx tsc --noEmit; fi

security:
	gitleaks git --no-banner --redact
	gitleaks dir --no-banner --redact
	uv run pip-audit --skip-editable

test:
	@mkdir -p test-results/junit test-results/coverage
	uv run pytest \
		--junitxml=test-results/junit/unit.xml \
		--cov \
		--cov-report=term-missing \
		--cov-report=xml:test-results/coverage/coverage.xml
	uv run coverage report --include="services/scheduling_api/src/scheduling_api/domain/*" --fail-under=100
	uv run coverage report --include="services/scheduling_api/src/scheduling_api/*" --fail-under=90
	uv run coverage report --include="packages/riverbend_agent/src/riverbend_agent/*" --fail-under=90
	uv run coverage report --include="services/conversation_gateway/src/conversation_gateway/*" --fail-under=80
	@if [ -d evals ] && ls evals/*.evalset.json >/dev/null 2>&1; then \
		if [ -n "$$GOOGLE_CLOUD_PROJECT" ]; then \
			uv run pytest evals/ -n auto --num-runs=1; \
		else \
			echo "NOTICE: Skipping live evals (GOOGLE_CLOUD_PROJECT not set)."; \
		fi; \
	fi

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov
