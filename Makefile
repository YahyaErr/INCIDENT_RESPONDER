# Self-documenting: every target with a "## description" comment shows up in `make help`.

COMPOSE_FLAGS := --env-file .env -f docker-compose.yml
COMPOSE       := docker compose $(COMPOSE_FLAGS)
RUFF_VERSION  := 0.17.6
HADOLINT_IMG  := hadolint/hadolint:v2.15.1
RATE          ?= 20
DURATION      ?= 10m
export COMPOSE

.DEFAULT_GOAL := help
.PHONY: help build up down reset ps logs seed smoke lint load inject eval

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

.env:
	@echo "ERROR: .env not found. Run: cp .env.example .env" >&2; exit 1

build: .env ## Build all service images
	$(COMPOSE) build

up: .env ## Build, start everything, wait until healthy, seed the DB
	$(COMPOSE) up -d --build
	./scripts/wait-healthy.sh
	./scripts/seed-db.sh

down: .env ## Stop containers (volumes are kept)
	$(COMPOSE) down

reset: .env ## Wipe volumes, rebuild, restart, wait until healthy, seed
	$(COMPOSE) down -v
	$(MAKE) up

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

seed: .env ## Load seed data (200 products with stock); idempotent
	./scripts/seed-db.sh

smoke: .env ## End-to-end smoke test through the gateway
	./scripts/smoke.sh

load: .env ## Run k6 load: make load RATE=20 DURATION=10m
	$(COMPOSE) --profile load run --rm -e RATE=$(RATE) -e DURATION=$(DURATION) k6

inject: ## Inject a chaos scenario: make inject id=<scenario> (placeholder)
	@echo "Not implemented yet - Phase 3"

eval: ## Run the eval harness (placeholder)
	@echo "Not implemented yet - Phase 6"
