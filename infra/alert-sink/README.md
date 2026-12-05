# alert-sink

Temporary Alertmanager webhook receiver. `POST /alerts` logs each payload as JSON and keeps the last 200 in memory; `GET /alerts` returns them. `make alerts` prints a summary. Replaced by the agent in Phase 5.
