"""Version physical column names into a context candidate. Never activates it.

Why: since PR #233 the planner only accepts a dimension whose target column is
listed in `table_catalog[*].columns`. Contexts created before that (for example
demo-finance-v9) declare `key_columns`, `metric_columns` and `date_columns` but
no `columns`, so every grouping dimension is rejected. This tool records the
physical columns as versioned context data instead of teaching the runtime to
query `information_schema` on every request.

  physical  Read column names and base data types from `pg_catalog`
            (`pg_attribute`/`pg_class`; no data rows) in a READ ONLY
            transaction, ONLY for the tables already declared in the source
            snapshot's table catalog. `information_schema.columns` is not used
            because it hides schemas the reader has no USAGE on. Needs POSTGRES_DSN
            in the environment, never on the command line. Writes a private
            0600 file and prints only counts.

  apply     Offline. Copy those columns into every catalog table of a raw
            snapshot (as `[{"name", "data_type"}]`), advance the semantic
            version and verify that nothing but the version, the fingerprint
            and the catalog `columns` changed. Refuses if any catalog table has
            no physical columns, or if a declared key/metric/date column does
            not exist physically. Writes candidate + report, both 0600.

No LLM call, no SQL generation or execution against business data, no write to
any database, and no activation. Publishing remains a separate, human-approved
step.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.context_normalizer import normalize_context_snapshot  # noqa: E402
from app.domain.context_validator import validate_context_snapshot  # noqa: E402

PHYSICAL_CONTRACT = "physical-catalog-columns-v1"
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")
_MAX_INPUT_BYTES = 32 * 1024 * 1024
_MAX_COLUMNS_PER_TABLE = 1600
_DECLARED_COLUMN_FIELDS = ("key_columns", "metric_columns", "date_columns")

# pg_catalog instead of information_schema: information_schema.columns hides
# every column of a schema the reader has no USAGE on, while pg_class and
# pg_attribute expose only names and types (no rows) and are readable by
# default. format_type(..., NULL) yields the base type name without modifiers
# ("numeric", "character varying", "date"), matching information_schema's
# data_type for ordinary columns.
_COLUMNS_QUERY = """
SELECT n.nspname AS table_schema,
       c.relname AS table_name,
       a.attname AS column_name,
       format_type(a.atttypid, NULL) AS data_type
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE a.attnum > 0
  AND NOT a.attisdropped
  AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
  AND (n.nspname, c.relname) IN (
    SELECT s, t FROM unnest(%(schemas)s::text[], %(tables)s::text[]) AS u(s, t)
  )
ORDER BY n.nspname, c.relname, a.attnum
"""

class CatalogColumnsError(RuntimeError):
    """Fixed-code failure; never carries DSN, rows or catalog content."""


def _write_private_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise CatalogColumnsError("OUTPUT_EXISTS") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")


def _read_json(path: Path, *, code: str) -> Any:
    try:
        if path.stat().st_size > _MAX_INPUT_BYTES:
            raise CatalogColumnsError(code + "_TOO_LARGE")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogColumnsError(code + "_UNREADABLE") from exc


def _catalog_key(raw: Mapping[str, Any]) -> str:
    for key in ("catalogo", "table_catalog"):
        if key in raw:
            return key
    raise CatalogColumnsError("SOURCE_CATALOG_MISSING")


def _version_key(raw: Mapping[str, Any]) -> str:
    for key in ("semantic_agent_version", "version"):
        if key in raw:
            return key
    raise CatalogColumnsError("SOURCE_VERSION_MISSING")


def catalog_tables(raw: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(schema, table) pairs declared by the source catalog, validated."""
    normalized = normalize_context_snapshot(raw)
    pairs: list[tuple[str, str]] = []
    for table in normalized.get("table_catalog", []):
        schema = table.get("schema_name")
        name = table.get("table_name")
        if not (isinstance(schema, str) and _IDENTIFIER.fullmatch(schema)
                and isinstance(name, str) and _IDENTIFIER.fullmatch(name)):
            raise CatalogColumnsError("SOURCE_CATALOG_IDENTIFIER_INVALID")
        pairs.append((schema, name))
    if not pairs or len(set(pairs)) != len(pairs):
        raise CatalogColumnsError("SOURCE_CATALOG_INVALID")
    return pairs


def group_physical_rows(
    rows: Sequence[Mapping[str, Any]],
    expected: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    allowed = set(expected)
    tables: dict[tuple[str, str], list[dict[str, str]]] = {}
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        schema, table = row.get("table_schema"), row.get("table_name")
        column, data_type = row.get("column_name"), row.get("data_type")
        if (
            (schema, table) not in allowed
            or not isinstance(column, str) or not _IDENTIFIER.fullmatch(column)
            or not isinstance(data_type, str) or not 0 < len(data_type) <= 64
        ):
            raise CatalogColumnsError("PHYSICAL_ROW_OUT_OF_SCOPE")
        ident = (schema, table, column)
        if ident in seen:
            raise CatalogColumnsError("PHYSICAL_COLUMN_DUPLICATE")
        seen.add(ident)
        tables.setdefault((schema, table), []).append(
            {"name": column, "data_type": data_type}
        )
    if any(len(cols) > _MAX_COLUMNS_PER_TABLE for cols in tables.values()):
        raise CatalogColumnsError("PHYSICAL_TABLE_TOO_WIDE")
    return {
        "contract": PHYSICAL_CONTRACT,
        "tables": [
            {"schema_name": s, "table_name": t, "columns": tables[(s, t)]}
            for (s, t) in sorted(tables)
        ],
    }


def _strip_catalog_columns(normalized: Mapping[str, Any]) -> dict[str, Any]:
    result = deepcopy(dict(normalized))
    result.pop("version", None)
    result.pop("fingerprint", None)
    # The normalizer exposes the catalog as `table_catalog` and as the legacy
    # `tables` view (top level and under `legacy`); only `columns` may differ.
    legacy = result.get("legacy")
    views = [result.get("table_catalog"), result.get("tables")]
    if isinstance(legacy, dict):
        views.append(legacy.get("tables"))
    for view in views:
        for table in view or []:
            if isinstance(table, dict):
                table.pop("columns", None)
    return result


def _declared_names(value: Any) -> list[str]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str)]
    return []


def apply_columns(
    *,
    raw_snapshot: Mapping[str, Any],
    expected_fingerprint: str,
    candidate_version: str,
    physical: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(physical, Mapping) or physical.get("contract") != PHYSICAL_CONTRACT:
        raise CatalogColumnsError("PHYSICAL_FILE_INVALID")
    if (not isinstance(candidate_version, str) or not candidate_version.strip()
            or len(candidate_version) > 256):
        raise CatalogColumnsError("CANDIDATE_VERSION_INVALID")
    source = normalize_context_snapshot(raw_snapshot)
    if source["fingerprint"] != expected_fingerprint:
        raise CatalogColumnsError("SOURCE_FINGERPRINT_MISMATCH")
    if source["version"] == candidate_version.strip():
        raise CatalogColumnsError("VERSION_NOT_ADVANCED")

    by_table: dict[tuple[str, str], list[dict[str, str]]] = {}
    for table in physical.get("tables", []):
        if not isinstance(table, Mapping):
            raise CatalogColumnsError("PHYSICAL_FILE_INVALID")
        key = (table.get("schema_name"), table.get("table_name"))
        cols = table.get("columns")
        if not isinstance(cols, list) or not cols or key in by_table:
            raise CatalogColumnsError("PHYSICAL_FILE_INVALID")
        by_table[key] = [
            {"name": c["name"], "data_type": c["data_type"]} for c in cols
        ]

    candidate = deepcopy(dict(raw_snapshot))
    candidate[_version_key(candidate)] = candidate_version.strip()
    catalog_key = _catalog_key(candidate)
    records = candidate.get(catalog_key)
    if not isinstance(records, list):
        raise CatalogColumnsError("SOURCE_CATALOG_INVALID")
    missing_tables: list[str] = []
    undeclared: dict[str, list[str]] = {}
    for record in records:
        if not isinstance(record, dict):
            raise CatalogColumnsError("SOURCE_CATALOG_INVALID")
        key = (record.get("schema_name"), record.get("table_name"))
        cols = by_table.get(key)
        if cols is None:
            missing_tables.append(f"{key[0]}.{key[1]}")
            continue
        if record.get("columns") not in (None, "", [], "[]"):
            raise CatalogColumnsError("SOURCE_ALREADY_DECLARES_COLUMNS")
        physical_names = {c["name"] for c in cols}
        normalized_record = next(
            t for t in source["table_catalog"]
            if (t.get("schema_name"), t.get("table_name")) == key
        )
        absent = sorted(
            name
            for field in _DECLARED_COLUMN_FIELDS
            for name in _declared_names(normalized_record.get(field))
            if name not in physical_names
        )
        if absent:
            undeclared[f"{key[0]}.{key[1]}"] = absent
        record["columns"] = cols
    if missing_tables:
        raise CatalogColumnsError("PHYSICAL_TABLE_MISSING:" + ",".join(sorted(missing_tables)))
    if undeclared:
        raise CatalogColumnsError(
            "DECLARED_COLUMN_NOT_PHYSICAL:" + json.dumps(undeclared, sort_keys=True)
        )

    result = normalize_context_snapshot(candidate)
    if validate_context_snapshot(result)["status"] != "valid":
        raise CatalogColumnsError("CANDIDATE_CONTEXT_INVALID")
    if result["fingerprint"] == source["fingerprint"]:
        raise CatalogColumnsError("FINGERPRINT_NOT_ADVANCED")
    if _strip_catalog_columns(result) != _strip_catalog_columns(source):
        raise CatalogColumnsError("UNAPPROVED_CONTEXT_CHANGES")
    report = {
        "status": "PREPARED_NOT_ACTIVATED",
        "activation": "NOT_AUTHORIZED",
        "source_version": source["version"],
        "source_fingerprint": source["fingerprint"],
        "candidate_version": result["version"],
        "candidate_fingerprint": result["fingerprint"],
        "tables_with_columns": len(by_table),
        "column_count": sum(len(c) for c in by_table.values()),
    }
    return candidate, report


def _physical(args: argparse.Namespace) -> int:
    import psycopg
    from psycopg.rows import dict_row

    dsn = os.environ.get("POSTGRES_DSN", "").strip()
    if not dsn:
        raise CatalogColumnsError("POSTGRES_DSN_MISSING")
    raw = _read_json(Path(args.source), code="SOURCE")
    pairs = catalog_tables(raw)
    try:
        with psycopg.connect(dsn, connect_timeout=10, row_factory=dict_row) as conn:
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(_COLUMNS_QUERY, {
                    "schemas": [p[0] for p in pairs],
                    "tables": [p[1] for p in pairs],
                })
                rows = cursor.fetchall()
            conn.rollback()
    except psycopg.Error as exc:
        raise CatalogColumnsError("PHYSICAL_QUERY_FAILED") from exc
    physical = group_physical_rows(rows, pairs)
    _write_private_json(Path(args.output), physical)
    print("CATALOG_COLUMNS_PHYSICAL=PASS")
    print("CATALOG_COLUMNS_DECLARED_TABLES=%d" % len(pairs))
    print("CATALOG_COLUMNS_PHYSICAL_TABLES=%d" % len(physical["tables"]))
    print("CATALOG_COLUMNS_PHYSICAL_COLUMNS=%d" % sum(
        len(t["columns"]) for t in physical["tables"]))
    return 0


def _apply(args: argparse.Namespace) -> int:
    raw = _read_json(Path(args.source), code="SOURCE")
    physical = _read_json(Path(args.physical), code="PHYSICAL")
    if not isinstance(raw, Mapping):
        raise CatalogColumnsError("SOURCE_INVALID")
    candidate, report = apply_columns(
        raw_snapshot=raw,
        expected_fingerprint=args.expected_fingerprint,
        candidate_version=args.candidate_version,
        physical=physical,
    )
    out = Path(args.output_dir)
    _write_private_json(out / "candidate-raw-snapshot.json", candidate)
    _write_private_json(out / "candidate-report.json", report)
    print("CATALOG_COLUMNS_APPLY=" + report["status"])
    print("CATALOG_COLUMNS_CANDIDATE_VERSION=" + report["candidate_version"])
    print("CATALOG_COLUMNS_CANDIDATE_FINGERPRINT=" + report["candidate_fingerprint"])
    print("CATALOG_COLUMNS_ACTIVATION=NOT_AUTHORIZED")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    phys = sub.add_parser("physical")
    phys.add_argument("--source", required=True)
    phys.add_argument("--output", required=True)
    app = sub.add_parser("apply")
    app.add_argument("--source", required=True)
    app.add_argument("--physical", required=True)
    app.add_argument("--expected-fingerprint", required=True)
    app.add_argument("--candidate-version", required=True)
    app.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    try:
        return _physical(args) if args.command == "physical" else _apply(args)
    except CatalogColumnsError as exc:
        print("CATALOG_COLUMNS_ERROR=" + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
