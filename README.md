# Autonomous Incident Responder

A local docker-compose sandbox of small microservices with full observability, where a chaos
injector breaks things (memory leaks, bad deploys, DB connection exhaustion) and an LLM agent
diagnoses the incident, proposes a fix through an allowlisted executor after human approval,
verifies recovery and writes a postmortem. An eval harness measures MTTR and root-cause accuracy
across ~40 scenarios, and a Next.js UI shows a live timeline.

## Prerequisites
- Docker with Compose v2
- make
- [uv](https://docs.astral.sh/uv/)
- Windows users: use WSL

## Observability
Grafana http://localhost:3000 (admin / `GRAFANA_ADMIN_PASSWORD` from `.env`), Prometheus
http://localhost:9090, Alertmanager http://localhost:9093. Ports are configurable in `.env`.

## Quick start
```
cp .env.example .env
make up      # build + start everything, wait healthy, seed
make smoke   # end-to-end check (needs curl + python3)
make load RATE=20 DURATION=3m
make check-obs  # metrics, logs and tracing end to end
make help    # all commands
```

Status: Phase 3 (in progress: Part A, fault and feature flags, done)
