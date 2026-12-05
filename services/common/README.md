# common

Shared internal package installed by every service: `config` (pydantic-settings), `db` (pool + the single `connection()` / `transaction()` helper), `http` (httpx client factory), `logging` (`get_logger`), `app` (`create_app` with /health, /ready, middleware hook).
