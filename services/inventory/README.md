# inventory

`GET /stock/{id}` (Redis cache, TTL from `CACHE_TTL_SECONDS`), `POST /stock/reserve` (SELECT ... FOR UPDATE, 409 if insufficient), `POST /stock/release`. Cache code is in `inventory/cache.py`.
