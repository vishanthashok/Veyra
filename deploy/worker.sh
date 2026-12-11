#!/usr/bin/env bash
# Dedicated background job worker process for Heroku / container deployments.
set -euo pipefail

cd /app/backend
exec python -m app.worker
