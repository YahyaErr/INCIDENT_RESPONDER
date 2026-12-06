# Self-documenting: every target with a "## description" comment shows up in `make help`.

COMPOSE_FLAGS := --env-file .env -f docker-compose.yml -f docker-compose.observability.yml -f docker-compose.tooling.yml
COMPOSE       := docker compose $(COMPOSE_FLAGS)
RUFF_VERSION  := 0.17.6
HADOLINT_IMG  := hadolint/hadolint:v2.15.1
PROM_IMG      := prom/prometheus:v3.16.0
AM_IMG        := prom/alertmanager:v0.35.1
PROMTOOL      := docker run --rm -v $(CURDIR)/infra/prometheus:/etc/prometheus:ro -w /etc/prometheus --entrypoint promtool $(PROM_IMG)
RATE          ?= 20
DURATION      ?= 10m
# Release variants built by `make images` (baselines come from compose, tags in .env).
VARIANTS      := payments:1.0.1 payments:1.0.2 payments:1.1.0 inventory:1.0.1 inventory:1.0.2 \
                 inventory:1.0.3 orders:1.0.1 orders:1.1.0
DEPLOYER      = http://127.0.0.1:$${DEPLOYER_PORT:-8091}
actor         ?= $(USER)
export COMPOSE

.DEFAULT_GOAL := help
.PHONY: help build up down reset ps logs seed smoke lint load targets alerts check-obs images deploy deploys inject eval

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

lint: ## Run ruff, hadolint, promtool (config, rules, rule tests) and amtool
	uvx ruff@$(RUFF_VERSION) check .
	uvx ruff@$(RUFF_VERSION) format --check .
	@files=$$(find . -name 'Dockerfile*' -not -path './node_modules/*' -not -path './.git/*'); \
	if [ -z "$$files" ]; then echo "hadolint: no Dockerfiles yet, skipping"; \
	elif command -v hadolint >/dev/null; then hadolint $$files; \
	else for f in $$files; do docker run --rm -i $(HADOLINT_IMG) < $$f || exit 1; done; fi
	$(PROMTOOL) check config --syntax-only prometheus.yml
	$(PROMTOOL) check rules rules/recording.yml rules/alerts.yml
	$(PROMTOOL) test rules tests/alerts_test.yml
	docker run --rm -v $(CURDIR)/infra/alertmanager:/etc/alertmanager:ro --entrypoint amtool $(AM_IMG) check-config /etc/alertmanager/alertmanager.yml

seed: .env ## Load seed data (200 products with stock); idempotent
	./scripts/seed-db.sh

smoke: .env ## End-to-end smoke test through the gateway
	./scripts/smoke.sh

load: .env ## Run k6 load: make load RATE=20 DURATION=10m
	$(COMPOSE) --profile load run --rm --no-deps -e RATE=$(RATE) -e DURATION=$(DURATION) k6

targets: .env ## Show Prometheus scrape target health
	@. ./.env; curl -fsS http://127.0.0.1:$${PROMETHEUS_PORT:-9090}/api/v1/targets | python3 -c 'import sys,json; [print(t["health"].ljust(8), t["labels"]["job"].ljust(18), t["scrapeUrl"].ljust(42), t["lastError"]) for t in json.load(sys.stdin)["data"]["activeTargets"]]'

alerts: .env ## Print what alert-sink has received (oldest first)
	@$(COMPOSE) exec -T alert-sink python -c 'import json,urllib.request; [print(e["received_at"], a["status"].upper().ljust(8), a["labels"].get("alertname","").ljust(24), a["labels"].get("service","").ljust(14), a["labels"].get("severity","")) for e in json.load(urllib.request.urlopen("http://localhost:8000/alerts")) for a in e["payload"]["alerts"]] or print("(no alerts received)")'

check-obs: .env ## Verify targets, build_info, Loki logs and cross-service tracing
	./scripts/check-observability.sh

images: .env ## Build baseline images and every release variant
	$(COMPOSE) build
	@for v in $(VARIANTS); do svc=$${v%%:*}; tag=$${v##*:}; \
		echo "build incident-lab/$$svc:$$tag"; \
		docker build -q --build-arg SERVICE_VERSION=$$tag -t incident-lab/$$svc:$$tag \
			-f services/$$svc/Dockerfile . >/dev/null || exit 1; done
	@docker images --format '{{.Repository}}:{{.Tag}}' 'incident-lab/*' | sort

deploy: .env ## Deploy a release: make deploy s=payments tag=1.0.1 [msg="..."] [actor=you]
	@test -n "$(s)" -a -n "$(tag)" || { echo "usage: make deploy s=<service> tag=<x.y.z>"; exit 1; }
	@. ./.env; curl -sS -X POST $(DEPLOYER)/deploy -H 'Content-Type: application/json' \
		-d '{"service":"$(s)","tag":"$(tag)","actor":"$(actor)","message":"$(msg)"}' | python3 -m json.tool

deploys: .env ## Change history: make deploys [s=payments] [since=2h]
	@. ./.env; curl -fsS -G $(DEPLOYER)/deploys --data-urlencode "service=$(s)" --data-urlencode "since=$(since)" | \
		python3 -c 'import sys,json; d=json.load(sys.stdin); [print(c["time"], c["kind"].ljust(12), (c.get("service") or "-").ljust(13), c["actor"].ljust(12), c["message"], ("[" + c["status"] + ", health=" + str(c.get("health")) + "]") if "status" in c else "", ("migrations=" + ",".join(c["migrations"])) if c.get("migrations") else "", ("diff=" + json.dumps(c["config_diff"])) if c.get("config_diff") else "") for c in d["changes"]] or print("(no changes)"); [print("note:", n) for n in d["notes"]]'

inject: ## Inject a chaos scenario: make inject id=<scenario> (placeholder)
	@echo "Not implemented yet - Phase 3"

eval: ## Run the eval harness (placeholder)
	@echo "Not implemented yet - Phase 6"
