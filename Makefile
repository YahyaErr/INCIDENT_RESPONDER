# Self-documenting: every target with a "## description" comment shows up in `make help`.

COMPOSE_FLAGS := --env-file .env -f docker-compose.yml -f docker-compose.observability.yml -f docker-compose.tooling.yml \
                 -f docker-compose.responder.yml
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
# Chaos injector: its own compose project (not visible to the observability stack).
MAIN_PROJECT  := $(shell sed -n "s/^COMPOSE_PROJECT_NAME=//p" .env 2>/dev/null)
CHAOS_COMPOSE := MAIN_PROJECT=$(MAIN_PROJECT) docker compose --env-file .env -p incident-lab-chaos -f docker-compose.chaos.yml
CHAOS         = http://127.0.0.1:$${CHAOS_PORT:-8090}
# Secrets for host-side commands (never mounted into a container): make secrets.
HOST_SECRETS  := secrets/host.env
CHAOS_CURL    = . ./.env; . ./$(HOST_SECRETS); curl -sS -H "X-Chaos-Token: $${CHAOS_TOKEN}"
export COMPOSE CHAOS_COMPOSE

.DEFAULT_GOAL := help
.PHONY: help secrets build up down reset ps logs seed smoke lint test load targets alerts check-obs images deploy deploys \
        scenarios inject soft-reset verify-scenario verify-all keys approve responder-shell check-responder-isolation test-executor check-read-gateway check-no-leaks drill drill-done eval \
        record-tool-fixtures pending review reject incidents incident postmortem graph

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

.env:
	@echo "ERROR: .env not found. Run: cp .env.example .env" >&2; exit 1

secrets: .env ## Create/refresh secrets/ (host.env + one env file per container); keeps existing values
	@python3 scripts/gen-secrets.py

$(HOST_SECRETS): .env
	@python3 scripts/gen-secrets.py

build: .env $(HOST_SECRETS) ## Build all service images (and the chaos injector)
	$(COMPOSE) build
	$(CHAOS_COMPOSE) build

up: .env secrets ## Build, start everything, wait until healthy, seed the DB
	$(COMPOSE) up -d --build
	./scripts/wait-healthy.sh
	./scripts/seed-db.sh
	$(CHAOS_COMPOSE) up -d --build --wait

down: .env ## Stop containers (volumes are kept)
	$(CHAOS_COMPOSE) down
	$(COMPOSE) down

reset: .env ## Wipe volumes, rebuild, restart, wait until healthy, seed (chaos run history is kept)
	$(CHAOS_COMPOSE) down
	$(COMPOSE) down -v
	$(MAKE) up

ps: .env ## Show container status
	$(COMPOSE) ps

logs: .env ## Tail logs; optionally one service: make logs s=postgres
	$(COMPOSE) logs -f --tail=100 $(s)

lint: ## Run ruff, hadolint, promtool, amtool, scenario schema and executor policy validation
	uvx ruff@$(RUFF_VERSION) check .
	uvx ruff@$(RUFF_VERSION) format --check .
	@files=$$(find . -name 'Dockerfile*' -not -path './node_modules/*' -not -path './.git/*'); \
	if [ -z "$$files" ]; then echo "hadolint: no Dockerfiles yet, skipping"; \
	elif command -v hadolint >/dev/null; then hadolint $$files; \
	else for f in $$files; do docker run --rm -i $(HADOLINT_IMG) < $$f || exit 1; done; fi
	$(PROMTOOL) check config --syntax-only prometheus.yml
	$(PROMTOOL) check rules rules/recording.yml rules/alerts.yml
	$(PROMTOOL) test rules tests/alerts_test.yml
	uv run --quiet --package chaos python -m chaos.validate
	uv run --quiet --package executor python -m executor.policy
	docker run --rm -v $(CURDIR)/infra/alertmanager:/etc/alertmanager:ro --entrypoint amtool $(AM_IMG) check-config /etc/alertmanager/alertmanager.yml

test: ## Unit tests (pytest): executor gate/tokens/policy/audit, responder tools, agent (needs Docker for a throwaway Postgres)
	uv run --quiet --package executor pytest -q executor/tests responder/tests
	uv run --quiet --package agent pytest -q agent/tests

seed: .env ## Load seed data (200 products with stock); idempotent
	./scripts/seed-db.sh

smoke: .env ## End-to-end smoke test through the gateway
	./scripts/smoke.sh

load: .env ## Run k6 load: make load RATE=20 DURATION=10m
	$(COMPOSE) --profile load run --rm --no-deps -e RATE=$(RATE) -e DURATION=$(DURATION) k6

targets: .env ## Show Prometheus scrape target health
	@. ./.env; curl -fsS http://127.0.0.1:$${PROMETHEUS_PORT:-9090}/api/v1/targets | python3 -c 'import sys,json; [print(t["health"].ljust(8), t["labels"]["job"].ljust(18), t["scrapeUrl"].ljust(42), t["lastError"]) for t in json.load(sys.stdin)["data"]["activeTargets"]]'

alerts: .env ## Print the alert webhooks the agent's orchestrator received (oldest first)
	@$(COMPOSE) exec -T responder python -c 'import json,urllib.request; [print(e["received_at"][:19], a["status"].upper().ljust(8), a["alertname"].ljust(24), a["service"].ljust(14), a["severity"]) for e in json.load(urllib.request.urlopen("http://localhost:8000/alerts")) for a in e["alerts"]] or print("(no alerts received)")'

check-obs: .env $(HOST_SECRETS) ## Verify targets, build_info, Loki logs and cross-service tracing
	./scripts/check-observability.sh

images: .env ## Build baseline images and every release variant
	$(COMPOSE) build
	@for v in $(VARIANTS); do svc=$${v%%:*}; tag=$${v##*:}; \
		echo "build incident-lab/$$svc:$$tag"; \
		docker build -q --build-arg SERVICE_VERSION=$$tag -t incident-lab/$$svc:$$tag \
			-f services/$$svc/Dockerfile . >/dev/null || exit 1; done
	@docker images --format '{{.Repository}}:{{.Tag}}' 'incident-lab/*' | sort

deploy: .env $(HOST_SECRETS) ## Deploy a release: make deploy s=payments tag=1.0.1 [msg="..."] [actor=you]
	@test -n "$(s)" -a -n "$(tag)" || { echo "usage: make deploy s=<service> tag=<x.y.z>"; exit 1; }
	@. ./.env; . ./$(HOST_SECRETS); curl -sS -X POST $(DEPLOYER)/deploy -H 'Content-Type: application/json' \
		-H "X-Deployer-Token: $${DEPLOYER_WRITE_TOKEN}" \
		-d '{"service":"$(s)","tag":"$(tag)","actor":"$(actor)","message":"$(msg)"}' | python3 -m json.tool

deploys: .env ## Change history: make deploys [s=payments] [since=2h]
	@. ./.env; curl -fsS -G $(DEPLOYER)/deploys --data-urlencode "service=$(s)" --data-urlencode "since=$(since)" | \
		python3 -c 'import sys,json; d=json.load(sys.stdin); [print(c["time"], c["kind"].ljust(12), (c.get("service") or "-").ljust(13), c["actor"].ljust(12), c["message"], ("[" + c["status"] + ", health=" + str(c.get("health")) + "]") if "status" in c else "", ("migrations=" + ",".join(c["migrations"])) if c.get("migrations") else "", ("diff=" + json.dumps(c["config_diff"])) if c.get("config_diff") else "") for c in d["changes"]] or print("(no changes)"); [print("note:", n) for n in d["notes"]]'

scenarios: .env $(HOST_SECRETS) ## List chaos scenarios
	@$(CHAOS_CURL) $(CHAOS)/scenarios | python3 -c 'import sys,json; [print(s["id"], s["difficulty"], s["category"].ljust(25), s["title"]) for s in json.load(sys.stdin)]'

inject: .env $(HOST_SECRETS) ## Inject a scenario (no load, no reset): make inject id=S03
	@test -n "$(id)" || { echo "usage: make inject id=<scenario>"; exit 1; }
	@$(CHAOS_CURL) -X POST $(CHAOS)/scenarios/$(id)/inject; echo

soft-reset: .env $(HOST_SECRETS) ## Soft reset to the baseline; waits for health and quiet alerts
	@$(CHAOS_CURL) --max-time 900 -X POST $(CHAOS)/reset | python3 -m json.tool

verify-scenario: .env $(HOST_SECRETS) ## Reset, load, inject, check alerts fire in time, reset: make verify-scenario id=S03
	@test -n "$(id)" || { echo "usage: make verify-scenario id=<scenario>"; exit 1; }
	python3 scripts/verify-scenario.py $(id)

verify-all: .env $(HOST_SECRETS) ## verify-scenario for every scenario, then a summary table
	python3 scripts/verify-scenario.py --all

check-read-gateway: .env ## Read gateway allowlist: allowed reads 200, everything else 403 (from the responder network)
	@docker run --rm --network $(MAIN_PROJECT)_responder --read-only --cap-drop ALL \
		-v $(CURDIR)/scripts/check-read-gateway.py:/check.py:ro --entrypoint python \
		incident-lab/inspector:1.0.0 /check.py

record-tool-fixtures: .env ## Record agent tool fixtures from the live stack: make record-tool-fixtures name=<fixture>
	@test -n "$(name)" || { echo "usage: make record-tool-fixtures name=<fixture>"; exit 1; }
	@docker run --rm --network $(MAIN_PROJECT)_responder --read-only --cap-drop ALL \
		--security-opt no-new-privileges -e PYTHONPATH=/src -e READ_GATEWAY_URL=http://read-gateway:8080 \
		-e EXECUTOR_URL=http://executor:8092 $(if $(t0),-e FIXTURE_T0=$(t0)) \
		-v $(CURDIR)/agent:/src:ro -v $(CURDIR)/catalog:/catalog:ro --entrypoint python \
		$$($(COMPOSE) config --images responder | grep '/responder:') \
		/src/tests/record_fixtures.py | gzip -9n > agent/tests/fixtures/$(name).json.gz.tmp
	@mv agent/tests/fixtures/$(name).json.gz.tmp agent/tests/fixtures/$(name).json.gz
	@echo "agent/tests/fixtures/$(name).json.gz: $$(wc -c < agent/tests/fixtures/$(name).json.gz) bytes"

keys: ## Approver Ed25519 key pair in secrets/approver/ (private key host only); force=1 rotates
	@uv run --quiet --frozen --package executor python scripts/keys.py $(if $(force),--force)

# Values reach approve.py through the environment, so JSON params need no extra shell quoting.
approve: export APPROVE_ACTION = $(action)
approve: export APPROVE_INCIDENT = $(incident)
approve: export APPROVE_PARAMS = $(params)
approve: export APPROVE_APPROVER = $(approver)
approve: .env ## Dry-run, confirm, sign: make approve action=restart incident=inc-0001 params='{"service":"orders"}' [approver=]
	@uv run --quiet --frozen --package executor python scripts/approve.py

pending: .env ## The agent's proposals waiting for a human decision
	@uv run --quiet --frozen --package executor python scripts/review.py pending

review: export REVIEW_APPROVER = $(approver)
review: .env ## Review a proposal, y/N on the terminal, sign one token per action: make review id=<proposal> [approver=]
	@test -n "$(id)" || { echo "usage: make review id=<proposal>"; exit 1; }
	@uv run --quiet --frozen --package executor python scripts/review.py review "$(id)"

reject: export REVIEW_APPROVER = $(approver)
reject: .env ## Reject a proposal: make reject id=<proposal> reason='...'
	@test -n "$(id)" -a -n "$(reason)" || { echo "usage: make reject id=<proposal> reason='...'"; exit 1; }
	@uv run --quiet --frozen --package executor python scripts/review.py reject "$(id)" "$(reason)"

incidents: .env ## The agent's latest incidents (status, outcome, time to recover)
	@python3 scripts/incidents.py list

incident: .env ## One incident's events: make incident id=<incident>
	@test -n "$(id)" || { echo "usage: make incident id=<incident>"; exit 1; }
	@python3 scripts/incidents.py show "$(id)"

postmortem: .env ## Write an incident's postmortem to reports/<incident>.md: make postmortem id=<incident>
	@test -n "$(id)" || { echo "usage: make postmortem id=<incident>"; exit 1; }
	@python3 scripts/incidents.py postmortem "$(id)"

graph: ## The agent's graph as Mermaid into docs/agent-graph.md
	@uv run --quiet --frozen --package agent python -m agent.graph_doc docs/agent-graph.md

responder-shell: .env ## Shell in the responder container (q, logs, changes, alerts, db, act)
	$(COMPOSE) exec responder sh

check-responder-isolation: .env $(HOST_SECRETS) ## From inside the responder: reads/dry runs work, everything else is blocked
	@ips=$$(ip -4 -o addr show 2>/dev/null | awk '$$4 !~ /^127\./ {split($$4, a, "/"); print a[1]}' | tr '\n' ' '); \
	ports=$$(ss -ltnH 2>/dev/null | awk '{n=split($$4, a, ":"); print a[n]}' | sort -un | tr '\n' ' '); \
	$(COMPOSE) exec -T -e HOST_IPS="$$ips" -e HOST_PORTS="$$ports 22 80 443" responder sh -s < scripts/check-responder-isolation.sh
	@python3 scripts/check-responder-env.py

test-executor: .env $(HOST_SECRETS) ## Live gate test (401/403/409/422/423/429/409); asks once before signing test tokens
	@./scripts/test-executor.sh

check-no-leaks: .env $(HOST_SECRETS) ## Fail if Loki, Prometheus, deploy history or catalog/ reveal injected failures
	./scripts/check-no-leaks.sh

drill: .env $(HOST_SECRETS) ## Start a drill: reset, load, inject a random scenario (not shown) [id=S06] (docs/drills.md)
	@python3 scripts/drill.py start $(id)

drill-done: .env $(HOST_SECRETS) ## Finish a drill: check recovery, record eval/human_baseline.csv (record=0: don't), reveal the answer
	@outcome="$(outcome)" diagnosis="$(diagnosis)" record="$(record)" python3 scripts/drill.py done

eval: ## Run the eval harness (placeholder)
	@echo "Not implemented yet - Phase 6"
