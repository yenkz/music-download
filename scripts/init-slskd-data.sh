#!/bin/bash
set -euo pipefail

# Compose stops the previous slskd container before starting this one. Keep the
# source for rollback and copy any SQLite WAL files along with their databases.
if [ ! -e /app/data/.initialized ]; then
    tar -C /legacy-data --exclude='*.db-shm' -cf - . |
        tar -C /app/data --no-same-owner --no-same-permissions -xf -
    touch /app/data/.initialized
fi

exec /entrypoint.sh "$@"
