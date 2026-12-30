#!/usr/bin/env bash
set -euo pipefail
DATANEXUS_FIXED_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export DATANEXUS_FIXED_ROOT
export ANNOTATOR_FIXED_ROOT="${ANNOTATOR_FIXED_ROOT:-$(dirname "$DATANEXUS_FIXED_ROOT")/local-app-progress-fix}"
DEPLOYMENT_CONFIG_ROOT="${DATANEXUS_CONFIG_ROOT:-/home/easemyai/Documents/datanexus}"
exec docker compose --project-name unified_platform --project-directory "$DEPLOYMENT_CONFIG_ROOT" \
  --env-file "$DEPLOYMENT_CONFIG_ROOT/.env" \
  -f "$DEPLOYMENT_CONFIG_ROOT/docker-compose.yml" \
  -f "$DATANEXUS_FIXED_ROOT/deploy/progress.override.yml" "$@"
