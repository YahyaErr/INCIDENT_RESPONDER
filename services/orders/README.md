# orders

`POST /orders` (reserve stock -> insert pending -> pay -> paid/payment_failed -> push to Redis list `notifications`) and `GET /orders/{id}`.
