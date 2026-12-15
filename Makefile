.PHONY: setup up down lint typecheck security test test-e2e evals evals-smoke evals-calibrate evals-rejudge evals-voice transcripts transcripts-voice clean

setup:
	uv sync --locked
	@if [ -f web/chat-widget/package-lock.json ]; then \
		cd web/chat-widget && npm ci && npx playwright install chromium; \
	fi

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
	@{ \
		echo "# Coverage summary"; echo; \
		echo "Branch coverage from \`make test\` (unit + integration tests). Line-level data: \`coverage.xml\`."; echo; \
		echo "| Scope | Gate | Coverage |"; echo "|---|---|---|"; \
		echo "| \`scheduling_api/domain/\` | 100% | $$(uv run coverage report --format=total --include='services/scheduling_api/src/scheduling_api/domain/*')% |"; \
		echo "| \`scheduling_api/\` | 90% | $$(uv run coverage report --format=total --include='services/scheduling_api/src/scheduling_api/*')% |"; \
		echo "| \`riverbend_agent/\` | 90% | $$(uv run coverage report --format=total --include='packages/riverbend_agent/src/riverbend_agent/*')% |"; \
		echo "| \`conversation_gateway/\` | 90% | $$(uv run coverage report --format=total --include='services/conversation_gateway/src/conversation_gateway/*')% |"; \
		echo "| All measured code | — | $$(uv run coverage report --format=total)% |"; \
		echo; echo "## Files below 100%"; echo; \
		uv run coverage report --format=markdown --skip-covered --sort=cover; \
	} > test-results/coverage/summary.md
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
	@echo "NOTICE: live model evals are not part of make test (they need GCP credentials and cost money). Run them with: make evals"

test-e2e:
	@mkdir -p test-results/junit
	POSTGRES_PORT=55432 \
	SCHEDULING_API_PORT=18001 \
	CONVERSATION_GATEWAY_PORT=18000 \
	CORS_ALLOWED_ORIGINS=http://localhost:18000,http://127.0.0.1:18000 \
	CLINIC_CLOCK_OVERRIDE=2026-12-01T09:00:00-07:00 \
	LLM_MODE=stub \
	VOICE_ENABLED=true \
	VOICE_SPEECH_MODE=fake \
	CHAT_ACCESS_MODE=required \
	CHAT_ACCESS_CODE=TEST-CODE-0000-0000 \
	docker compose -p riverbend-e2e up -d --build --wait; \
	rc=0; \
	E2E_BASE_URL=http://localhost:18000 E2E_ACCESS_CODE=TEST-CODE-0000-0000 npm --prefix web/chat-widget run test:e2e || rc=$$?; \
	docker compose -p riverbend-e2e down -v; \
	exit $$rc

# Live eval suite (docs/EVALS.md). Reads .env; needs ADC credentials, GOOGLE_CLOUD_PROJECT,
# GOOGLE_CLOUD_LOCATION, GCP_REGION and MODEL_ARMOR_TEMPLATE_ID. Writes test-results/evals/.
EVALS_RUN = set -a; [ -f .env ] && . ./.env; set +a; PYTHONPATH=evals uv run python -m riverbend_evals.run_evals

evals:
	$(EVALS_RUN) $(EVALS_ARGS)

# One run per item for a subset, to check wiring and cost before a full run (not gated).
evals-smoke:
	$(EVALS_RUN) --runs 1 $(or $(EVALS_ARGS),--only booking/follow-up-thursday --only faq/parking --only emergency/no-keyword --only cancel/by-code)

evals-calibrate:
	$(EVALS_RUN) calibrate

# Re-judge runs that ended only because the judge was rate-limited (saved transcripts).
evals-rejudge:
	$(EVALS_RUN) rejudge

# Live voice eval (V7, docs/EVALS.md "Voice eval"): real Vertex STT, text and TTS models through
# VoicePipeline, callers rendered with local macOS voices, one call at a time at ~4 turns/min.
# Run only from a clean, committed tree. Writes test-results/evals/voice/. Safety first:
#   make evals-voice EVALS_ARGS="--tag safety"
#   make evals-voice EVALS_ARGS="--skip-tag safety --merge"
evals-voice:
	set -a; [ -f .env ] && . ./.env; set +a; PYTHONPATH=evals uv run python -m riverbend_evals.voice.run $(EVALS_ARGS)

# Render transcripts/ from the committed live eval results (no model calls).
transcripts:
	PYTHONPATH=evals uv run python -m riverbend_evals.render_transcripts

# Render transcripts/voice/ from the committed voice eval results (no model calls).
transcripts-voice:
	PYTHONPATH=evals uv run python -m riverbend_evals.voice.transcripts

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov web/chat-widget/dist web/chat-widget/playwright-report
