# Self-documenting: every target with a "## description" comment shows up in `make help`.

COMPOSE_FLAGS := --env-file .env -f docker-compose.yml
COMPOSE       := docker compose $(COMPOSE_FLAGS)
RUFF_VERSION  := 0.17.6
HADOLINT_IMG  := hadolint/hadolint:v2.15.1

.DEFAULT_GOAL := help
.PHONY: help up down reset ps logs lint load inject eval

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

.env:
	@echo "ERROR: .env not found. Run: cp .env.example .env" >&2; exit 1

up: .env ## Start postgres and redis in the background
	$(COMPOSE) up -d

down: .env ## Stop containers (volumes are kept)
	$(COMPOSE) down

reset: .env ## Wipe volumes, restart, wait until healthy
	$(COMPOSE) down -v
	$(COMPOSE) up -d
	COMPOSE="$(COMPOSE)" ./scripts/wait-healthy.sh

ps: .env ## Show container status
	$(COMPOSE) ps

logs: .env ## Tail logs; optionally one service: make logs s=postgres
	$(COMPOSE) logs -f --tail=100 $(s)

lint: ## Run ruff (check + format check) and hadolint on Dockerfiles
	uvx ruff@$(RUFF_VERSION) check .
	uvx ruff@$(RUFF_VERSION) format --check .
	@files=$$(find . -name 'Dockerfile*' -not -path './node_modules/*' -not -path './.git/*'); \
	if [ -z "$$files" ]; then echo "hadolint: no Dockerfiles yet, skipping"; \
	elif command -v hadolint >/dev/null; then hadolint $$files; \
	else for f in $$files; do docker run --rm -i $(HADOLINT_IMG) < $$f || exit 1; done; fi

load: ## Generate load against the stack (placeholder)
	@echo "Not implemented yet - Phase 1"

inject: ## Inject a chaos scenario: make inject id=<scenario> (placeholder)
	@echo "Not implemented yet - Phase 3"

eval: ## Run the eval harness (placeholder)
	@echo "Not implemented yet - Phase 6"
