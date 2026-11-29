.PHONY: setup up down lint typecheck security test test-e2e clean

setup:
	uv sync --locked
	@if [ -f web/chat-widget/package-lock.json ]; then cd web/chat-widget && npm ci; fi

up:
	docker compose up -d --build

down:
	docker compose down

lint:
	uv lock --check
	uv run ruff check .
	uv run ruff format --check .
	uv run lint-imports
	actionlint
	@if command -v terraform >/dev/null 2>&1; then terraform fmt -check -recursive infra/terraform; fi
	@if [ -f web/chat-widget/package.json ]; then cd web/chat-widget && npm run lint; fi

typecheck:
	uv run mypy --strict packages services tests evals
	@if [ -f web/chat-widget/package.json ]; then cd web/chat-widget && npx tsc --noEmit; fi

security:
	gitleaks git --no-banner --redact
	gitleaks dir --no-banner --redact
	uv run pip-audit --skip-editable
	@if [ -f web/chat-widget/package-lock.json ]; then cd web/chat-widget && npm audit; fi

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
	uv run coverage report --include="services/conversation_gateway/src/conversation_gateway/*" --fail-under=90
	@if [ -f web/chat-widget/package.json ]; then \
		cd web/chat-widget && npm run build && npm run test:ci; \
	fi
	@if [ -f web/chat-widget/package.json ] && [ -z "$$SKIP_E2E" ]; then \
		if [ -n "$$E2E_BASE_URL" ]; then \
			cd web/chat-widget && npm run test:e2e; \
		elif docker compose version >/dev/null 2>&1; then \
			$(MAKE) test-e2e; \
		else \
			echo "NOTICE: Skipping Playwright compose E2E (docker compose not available; set E2E_BASE_URL=http://localhost:8000 against a running stack to run)."; \
		fi; \
	fi
	@if [ -d evals ] && ls evals/*.evalset.json >/dev/null 2>&1; then \
		if [ -n "$$GOOGLE_CLOUD_PROJECT" ]; then \
			uv run pytest evals/ -n auto --num-runs=1; \
		else \
			echo "NOTICE: Skipping live evals (GOOGLE_CLOUD_PROJECT not set)."; \
		fi; \
	fi

test-e2e:
	@mkdir -p test-results/junit
	POSTGRES_PORT=55432 \
	SCHEDULING_API_PORT=18001 \
	CONVERSATION_GATEWAY_PORT=18000 \
	CORS_ALLOWED_ORIGINS=http://localhost:18000,http://127.0.0.1:18000 \
	CLINIC_CLOCK_OVERRIDE=2026-12-01T09:00:00-07:00 \
	LLM_MODE=stub \
	CHAT_ACCESS_MODE=required \
	CHAT_ACCESS_CODE=TEST-CODE-0000-0000 \
	docker compose -p riverbend-e2e up -d --build --wait; \
	rc=0; \
	E2E_BASE_URL=http://localhost:18000 E2E_ACCESS_CODE=TEST-CODE-0000-0000 npm --prefix web/chat-widget run test:e2e || rc=$$?; \
	docker compose -p riverbend-e2e down -v; \
	exit $$rc

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov web/chat-widget/dist web/chat-widget/playwright-report
