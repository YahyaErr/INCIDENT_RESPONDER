#!/bin/sh
# make test-executor: live gate test against the production executor, calls made from inside the
# responder. Asks once on the terminal before signing its test tokens (see scripts/test-executor.py).
# Output is also written to logs/test-executor.log (exit status in logs/test-executor.status).
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs
{
    uv run --quiet --frozen --package executor python scripts/test-executor.py 2>&1
    echo $? >logs/test-executor.status
} | tee logs/test-executor.log
exit "$(cat logs/test-executor.status)"
