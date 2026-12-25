#!/bin/bash
set -e

echo "============================================"
echo "  Memory Vault — starting up"
echo "============================================"

# A setting that cannot work ends the start here, with the app's own message.
# The settings are read from the environment by the app's code; none is pasted
# into the Python source below.
python -c 'import memory_vault.config'

# Wait for Postgres
echo "Waiting for database..."
started=$SECONDS
for i in $(seq 1 30); do
    if python -c '
import socket
from memory_vault.config import settings
s = socket.socket()
s.settimeout(2)
s.connect((settings.db_host, settings.db_port))
s.close()
' 2>/dev/null; then
        echo "Database is ready."
        break
    fi
    if [ "$i" -eq 30 ]; then
        python -c '
import sys
from memory_vault.cli import one_line
from memory_vault.config import settings
print(
    f"ERROR: Database not reachable at host {one_line(settings.db_host)}, "
    f"port {settings.db_port} after {sys.argv[1]} seconds. Check DB_HOST and DB_PORT.",
    file=sys.stderr,
)
' "$((SECONDS - started))"
        exit 1
    fi
    sleep 1
done

# Run migrations
echo "Running migrations..."
memory-vault migrate

# Page the vector index in, so the first real search is not the one that pays
# to read it off disk. `|| true` is belt and braces: the command already
# swallows its own failures, but this script runs under `set -e` and warming is
# an optimisation, never a reason to refuse to start.
echo "Warming vector index..."
memory-vault warm-index || true

# Show status
echo ""
memory-vault status

echo ""
echo "============================================"
echo "  Memory Vault is ready"
echo "============================================"
echo ""
echo "  REST API: http://${API_HOST:-0.0.0.0}:${API_PORT:-8000}"
echo "  Docs:     http://${API_HOST:-0.0.0.0}:${API_PORT:-8000}/docs"
echo ""

# Start the REST API (uvicorn)
exec memory-vault api
