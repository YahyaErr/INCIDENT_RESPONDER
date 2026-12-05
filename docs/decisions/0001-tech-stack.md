# 0001: Tech stack

Status: accepted (Phase 0)

## Decision

| Area | Choice | Why |
|---|---|---|
| Services, executor, chaos, agent, eval | Python 3.12 + FastAPI | One language across the backend; FastAPI gives async, typing and easy metrics/health endpoints. |
| Python packaging | uv | Fast, reproducible installs and lockfiles; `uvx` runs tools without global installs. |
| UI (Phase 8) | Next.js + TypeScript | Good fit for a live timeline; typed end to end. |
| Containers | Docker Compose v2 | Whole sandbox runs locally with one command; no cluster needed. |
| Lint/format | ruff, hadolint, prettier (UI, later) | One fast tool per language; enforced in `make lint` and CI. |
| CI | GitHub Actions | Repo is hosted on GitHub; lint and compose validation on every push/PR. |
| Images | Always pinned to exact tags | Reproducible runs; failures come from chaos injection, not image drift. |

Pinned at Phase 0: `postgres:18.7-alpine3.23` (18 chosen over the brand-new 19.0 as the mature major),
`redis:8.8.5-alpine3.23`.

## Notes

- The `backend` network is a plain bridge network, not `internal: true`. Docker cannot publish ports
  from containers attached only to an internal network, and we want host access to Postgres and Redis.
  Ports are bound to 127.0.0.1 only. Revisit if isolation from the internet becomes important.
- Ruff config is shared via the root `pyproject.toml`; each package adds its own for dependencies.

## Consequences

Contributors need Docker, make and uv. Windows users should use WSL.
