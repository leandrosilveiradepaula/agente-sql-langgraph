#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=load_semantic_migration_env.sh
source "${ROOT_DIR}/scripts/load_semantic_migration_env.sh"

CONFIRM_VALUE="APLICAR_TABLE_CATALOG_COLUMNS"
MIGRATION="${ROOT_DIR}/scripts/migrations/022_add_table_catalog_columns.sql"

if [[ ! "${POSTGRES_CONTEXT_SCHEMA}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo "ERROR: POSTGRES_CONTEXT_SCHEMA must be a simple PostgreSQL identifier."
  exit 2
fi
if [[ "${CONFIRM_APPLY:-}" != "${CONFIRM_VALUE}" ]]; then
  echo "ABORTED: set CONFIRM_APPLY=${CONFIRM_VALUE} to continue."
  exit 2
fi
if ! command -v psql >/dev/null 2>&1; then
  echo "ERROR: psql is required."
  exit 3
fi

has_column() {
  psql "${SEMANTIC_MIGRATION_POSTGRES_DSN}" -X -A -t -v ON_ERROR_STOP=1 \
    -v context_schema="${POSTGRES_CONTEXT_SCHEMA}" <<'SQL'
SELECT COUNT(*)
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = :'context_schema'
  AND c.relname = 'ai_ducklake_table_catalog'
  AND a.attname = 'columns'
  AND NOT a.attisdropped;
SQL
}

before="$(has_column | tr -d '[:space:]')"
echo "PRECHECK: columns_field_present=${before}"
if [[ "${before}" != "0" ]]; then
  echo "SKIPPED: field already present. No write performed."
  exit 0
fi
psql "${SEMANTIC_MIGRATION_POSTGRES_DSN}" -X -v ON_ERROR_STOP=1 \
  -v context_schema="${POSTGRES_CONTEXT_SCHEMA}" -f "${MIGRATION}"
after="$(has_column | tr -d '[:space:]')"
echo "VERIFIED: columns_field_present=${after}"
[[ "${after}" == "1" ]]
