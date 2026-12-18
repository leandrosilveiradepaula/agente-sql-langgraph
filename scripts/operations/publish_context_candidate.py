"""Publish a prepared context candidate as a new legacy-table version.

Human-approved operation. It writes ONLY rows of the new
`semantic_agent_version`; existing versions are never updated or deleted and
nothing points the runtime at the new version (that stays a separate,
human-approved env change).

Scope is deliberately narrow. Relative to the source version, the candidate
may differ only in:
  * the version name;
  * `rule_content` of existing rules (for example `concept_roles`);
  * `columns` of existing catalog tables (needs migration 022);
  * `sql_filter_hint` of existing classification (`dre`) records.
Anything else (new/removed rows, other fields, aliases, DRE, patterns) is
refused with UNSUPPORTED_CANDIDATE_CHANGE before any write.

Everything runs in ONE transaction: copy the active source rows to the new
version, apply the allowed differences, reload the new version with the
runtime loader and compare its fingerprint with the expected candidate
fingerprint. Any mismatch rolls everything back. `--dry-run` always rolls
back. A real write also needs CONFIRM_PUBLISH=<candidate version>.

Needs SEMANTIC_MIGRATION_POSTGRES_DSN and POSTGRES_CONTEXT_SCHEMA in the
environment (never on the command line). Prints only counts and fingerprints.
No LLM call and no SQL against business data.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.context_normalizer import normalize_context_snapshot  # noqa: E402

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_MAX_INPUT_BYTES = 32 * 1024 * 1024
_DRE_KEY = ("dre_code", "nivel_1_bi")

# Same copy contract as migrations 012-021: active rows, explicit columns.
_COPY_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ai_ducklake_agent_rules", "is_active", (
        "rule_group", "rule_name", "rule_content", "applies_to_intents",
        "validation_hint", "severity", "priority", "is_active")),
    ("ai_ducklake_entity_aliases", "is_active", (
        "entity_type", "user_term", "canonical_value", "target_table",
        "target_column", "sql_filter_hint", "business_rule", "priority",
        "is_active")),
    ("ai_ducklake_dre_mapping", "is_active", (
        "dre_code", "nivel_1_bi", "business_description", "sign_convention",
        "category", "is_revenue", "is_deduction", "is_cost", "is_opex",
        "is_financial_result", "sql_filter_hint", "sort_order", "is_active")),
    ("ai_ducklake_sql_patterns", "is_active", (
        "intent_name", "pattern_name", "business_question_examples",
        "required_tables", "required_rules", "sql_pattern", "notes",
        "priority", "is_active")),
    ("ai_ducklake_table_catalog", "is_allowed", (
        "table_name", "schema_name", "table_type", "description", "grain",
        "primary_key", "key_columns", "metric_columns", "date_columns",
        "join_rules", "ai_hint", "priority", "is_allowed")),
)


class PublishError(RuntimeError):
    """Fixed-code failure; never carries DSN, rows or context content."""


def _read_json(path: Path) -> Any:
    try:
        if path.stat().st_size > _MAX_INPUT_BYTES:
            raise PublishError("CANDIDATE_TOO_LARGE")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PublishError("CANDIDATE_UNREADABLE") from exc


def _pick(raw: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in raw:
            return raw[key]
    raise PublishError("SNAPSHOT_SHAPE_INVALID")


def _as_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _without(record: Mapping[str, Any], *fields: str) -> dict[str, Any]:
    return {k: _as_json(v) for k, v in record.items() if k not in fields}


def _index(records: Any, key_fields: tuple[str, str], code: str) -> dict:
    if not isinstance(records, list):
        raise PublishError(code)
    result: dict[tuple[Any, Any], Mapping[str, Any]] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise PublishError(code)
        key = tuple(record.get(f) for f in key_fields)
        if key in result:
            raise PublishError(code)
        result[key] = record
    return result


def plan_publication(
    source_raw: Mapping[str, Any],
    candidate_raw: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the allowed differences, or refuse anything outside them."""
    for keys in (("entidades", "entities"), ("padroes", "query_patterns")):
        if _as_json(_pick(source_raw, *keys)) != _as_json(_pick(candidate_raw, *keys)):
            raise PublishError("UNSUPPORTED_CANDIDATE_CHANGE:" + keys[0])

    # Legacy storage identity of the classification collection.
    src_dre = _index(_pick(source_raw, "dre", "dre_mappings"),
                     _DRE_KEY, "DRE_INVALID")
    cand_dre = _index(_pick(candidate_raw, "dre", "dre_mappings"),
                      _DRE_KEY, "DRE_INVALID")
    if set(src_dre) != set(cand_dre):
        raise PublishError("UNSUPPORTED_CANDIDATE_CHANGE:dre")
    hint_updates = []
    for key in sorted(src_dre, key=lambda k: (str(k[0]), str(k[1]))):
        src, cand = src_dre[key], cand_dre[key]
        if _without(src, "sql_filter_hint") != _without(cand, "sql_filter_hint"):
            raise PublishError("UNSUPPORTED_CANDIDATE_CHANGE:dre")
        if _as_json(src.get("sql_filter_hint")) != _as_json(cand.get("sql_filter_hint")):
            hint_updates.append({
                "dre_code": key[0], "nivel_1_bi": key[1],
                "sql_filter_hint": _as_json(cand.get("sql_filter_hint")),
            })

    src_rules = _index(_pick(source_raw, "regras", "rules"),
                       ("rule_group", "rule_name"), "RULES_INVALID")
    cand_rules = _index(_pick(candidate_raw, "regras", "rules"),
                        ("rule_group", "rule_name"), "RULES_INVALID")
    if set(src_rules) != set(cand_rules):
        raise PublishError("UNSUPPORTED_CANDIDATE_CHANGE:regras")
    rule_updates = []
    for key in sorted(src_rules, key=lambda k: (str(k[0]), str(k[1]))):
        src, cand = src_rules[key], cand_rules[key]
        if _without(src, "rule_content") != _without(cand, "rule_content"):
            raise PublishError("UNSUPPORTED_CANDIDATE_CHANGE:regras")
        if _as_json(src.get("rule_content")) != _as_json(cand.get("rule_content")):
            rule_updates.append({
                "rule_group": key[0], "rule_name": key[1],
                "rule_content": _as_json(cand.get("rule_content")),
            })

    src_tables = _index(_pick(source_raw, "catalogo", "table_catalog"),
                        ("schema_name", "table_name"), "CATALOG_INVALID")
    cand_tables = _index(_pick(candidate_raw, "catalogo", "table_catalog"),
                         ("schema_name", "table_name"), "CATALOG_INVALID")
    if set(src_tables) != set(cand_tables):
        raise PublishError("UNSUPPORTED_CANDIDATE_CHANGE:catalogo")
    column_updates = []
    for key in sorted(src_tables, key=lambda k: (str(k[0]), str(k[1]))):
        src, cand = src_tables[key], cand_tables[key]
        if _without(src, "columns") != _without(cand, "columns"):
            raise PublishError("UNSUPPORTED_CANDIDATE_CHANGE:catalogo")
        src_cols = _as_json(src.get("columns")) or []
        cand_cols = _as_json(cand.get("columns")) or []
        if src_cols != cand_cols:
            if not isinstance(cand_cols, list) or not all(
                isinstance(c, Mapping) and isinstance(c.get("name"), str)
                for c in cand_cols
            ):
                raise PublishError("CANDIDATE_COLUMNS_INVALID")
            column_updates.append({
                "schema_name": key[0], "table_name": key[1],
                "columns": cand_cols,
            })
    if not rule_updates and not column_updates and not hint_updates:
        raise PublishError("NO_CANDIDATE_CHANGE")
    return {"rule_updates": rule_updates, "column_updates": column_updates,
            "hint_updates": hint_updates}


def _publish(args: argparse.Namespace) -> int:
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    from app.adapters.postgres.context_repository import render_versioned_context_sql

    dsn = os.environ.get("SEMANTIC_MIGRATION_POSTGRES_DSN", "").strip()
    schema = os.environ.get("POSTGRES_CONTEXT_SCHEMA", "").strip()
    if not dsn:
        raise PublishError("SEMANTIC_MIGRATION_POSTGRES_DSN_MISSING")
    if not _IDENTIFIER.fullmatch(schema):
        raise PublishError("POSTGRES_CONTEXT_SCHEMA_INVALID")

    candidate_raw = _read_json(Path(args.candidate))
    if not isinstance(candidate_raw, Mapping):
        raise PublishError("CANDIDATE_INVALID")
    candidate = normalize_context_snapshot(candidate_raw)
    target = candidate["version"]
    if candidate["fingerprint"] != args.expected_candidate_fingerprint:
        raise PublishError("CANDIDATE_FINGERPRINT_MISMATCH")
    if target == args.source_version:
        raise PublishError("VERSION_NOT_ADVANCED")
    if not args.dry_run and os.environ.get("CONFIRM_PUBLISH") != target:
        raise PublishError("CONFIRM_PUBLISH_REQUIRED")

    load_sql = render_versioned_context_sql(context_schema=schema)

    def load(cursor: Any, version: str) -> dict[str, Any]:
        cursor.execute(load_sql, {"agent_version": version})
        row = cursor.fetchone()
        if not row:
            raise PublishError("VERSION_NOT_LOADED")
        return dict(row)

    def table(name: str) -> sql.Composed:
        return sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(name))

    with psycopg.connect(dsn, connect_timeout=10, row_factory=dict_row) as conn:
        try:
            with conn.cursor() as cur:
                source_raw = load(cur, args.source_version)
                source = normalize_context_snapshot(source_raw)
                if source["fingerprint"] != args.expected_source_fingerprint:
                    raise PublishError("SOURCE_FINGERPRINT_MISMATCH")
                plan = plan_publication(source_raw, candidate_raw)

                for name, _flag, _cols in _COPY_TABLES:
                    cur.execute(
                        sql.SQL("SELECT COUNT(*) AS n FROM {} WHERE agent_version = %s")
                        .format(table(name)), (target,))
                    if cur.fetchone()["n"]:
                        raise PublishError("TARGET_VERSION_EXISTS")
                if plan["column_updates"]:
                    cur.execute(
                        "SELECT COUNT(*) AS n FROM pg_catalog.pg_attribute a "
                        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = %s AND c.relname = 'ai_ducklake_table_catalog' "
                        "AND a.attname = 'columns' AND NOT a.attisdropped",
                        (schema,))
                    if cur.fetchone()["n"] != 1:
                        raise PublishError("CATALOG_COLUMNS_FIELD_MISSING")

                copied = 0
                for name, flag, cols in _COPY_TABLES:
                    col_list = sql.SQL(", ").join(sql.Identifier(c) for c in cols)
                    cur.execute(
                        sql.SQL(
                            "INSERT INTO {t} (agent_version, {cols}) "
                            "SELECT %s, {cols} FROM {t} "
                            "WHERE agent_version = %s AND {flag} = TRUE"
                        ).format(t=table(name), cols=col_list,
                                 flag=sql.Identifier(flag)),
                        (target, args.source_version))
                    copied += cur.rowcount

                for item in plan["rule_updates"]:
                    cur.execute(
                        sql.SQL(
                            "UPDATE {} SET rule_content = %s::jsonb "
                            "WHERE agent_version = %s AND rule_group = %s "
                            "AND rule_name = %s AND is_active = TRUE"
                        ).format(table("ai_ducklake_agent_rules")),
                        (json.dumps(item["rule_content"], ensure_ascii=False),
                         target, item["rule_group"], item["rule_name"]))
                    if cur.rowcount != 1:
                        raise PublishError("RULE_UPDATE_NOT_UNIQUE")
                for item in plan["column_updates"]:
                    cur.execute(
                        sql.SQL(
                            "UPDATE {} SET columns = %s::jsonb "
                            "WHERE agent_version = %s AND schema_name = %s "
                            "AND table_name = %s AND is_allowed = TRUE"
                        ).format(table("ai_ducklake_table_catalog")),
                        (json.dumps(item["columns"], ensure_ascii=False),
                         target, item["schema_name"], item["table_name"]))
                    if cur.rowcount != 1:
                        raise PublishError("CATALOG_UPDATE_NOT_UNIQUE")

                for item in plan["hint_updates"]:
                    cur.execute(
                        sql.SQL(
                            "UPDATE {} SET sql_filter_hint = %s::jsonb "
                            "WHERE agent_version = %s AND dre_code = %s "
                            "AND nivel_1_bi = %s AND is_active = TRUE"
                        ).format(table("ai_ducklake_dre_mapping")),
                        (json.dumps(item["sql_filter_hint"], ensure_ascii=False),
                         target, item["dre_code"], item["nivel_1_bi"]))
                    if cur.rowcount != 1:
                        raise PublishError("DRE_UPDATE_NOT_UNIQUE")

                published = normalize_context_snapshot(load(cur, target))
                if published["fingerprint"] != candidate["fingerprint"]:
                    raise PublishError("PUBLISHED_FINGERPRINT_MISMATCH")
        except BaseException:
            conn.rollback()
            raise
        if args.dry_run:
            conn.rollback()
        else:
            conn.commit()

    print("CONTEXT_PUBLISH=" + ("DRY_RUN_ROLLED_BACK" if args.dry_run else "COMMITTED"))
    print("CONTEXT_PUBLISH_SOURCE_VERSION=" + args.source_version)
    print("CONTEXT_PUBLISH_TARGET_VERSION=" + target)
    print("CONTEXT_PUBLISH_FINGERPRINT=" + published["fingerprint"])
    print("CONTEXT_PUBLISH_ROWS_COPIED=%d" % copied)
    print("CONTEXT_PUBLISH_RULES_UPDATED=%d" % len(plan["rule_updates"]))
    print("CONTEXT_PUBLISH_TABLES_WITH_COLUMNS=%d" % len(plan["column_updates"]))
    print("CONTEXT_PUBLISH_HINTS_UPDATED=%d" % len(plan["hint_updates"]))
    print("CONTEXT_PUBLISH_RUNTIME_POINTER=UNCHANGED")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--source-version", required=True)
    parser.add_argument("--expected-source-fingerprint", required=True)
    parser.add_argument("--expected-candidate-fingerprint", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        return _publish(args)
    except PublishError as exc:
        print("CONTEXT_PUBLISH_ERROR=" + str(exc), file=sys.stderr)
        return 2
    except Exception as exc:  # never echo driver messages (may contain DSN parts)
        print("CONTEXT_PUBLISH_ERROR=UNEXPECTED:" + type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
