"""Prepare a versioned `concept_roles` context candidate. Never activates it.

Two separate steps, so the database is touched only for a read-only export:

  export   Read the raw versioned semantic snapshot of ONE context version in a
           READ ONLY transaction and write it to a private 0600 file. Needs
           POSTGRES_DSN in the environment (never on the command line). Prints
           only version, fingerprint and collection counts.

  prepare  Offline. Apply a role map supplied by the operator (a versioned JSON
           file, never inferred by code) through
           `app.domain.semantic_role_migration.prepare_role_migration`, which
           refuses any change other than version + concept_roles. Optionally
           audit decisions/plans blindly with a questions file (questions only:
           no golden answers, SQL or benchmark expectations). Writes the
           candidate raw snapshot and an aggregated report, both 0600.

No LLM call, no SQL generation or execution, no write to any database, and no
activation. Publishing the candidate as a new SEMANTIC_AGENT_VERSION is a
separate, human-approved step.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.context_normalizer import normalize_context_snapshot  # noqa: E402
from app.domain.semantic_role_migration import (  # noqa: E402
    SemanticRoleMigrationRefused,
    audit_role_migration_questions,
    prepare_role_migration,
)

ROLE_FILE_CONTRACT = "concept-roles-map-v1"
_MAX_INPUT_BYTES = 32 * 1024 * 1024


class CandidateError(RuntimeError):
    """Fixed-code failure; never carries DSN, rows or catalog content."""


def _write_private_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise CandidateError("OUTPUT_EXISTS") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")


def _read_json(path: Path, *, code: str) -> Any:
    try:
        if path.stat().st_size > _MAX_INPUT_BYTES:
            raise CandidateError(code + "_TOO_LARGE")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CandidateError(code + "_UNREADABLE") from exc


def _catalog_concepts(raw_snapshot: Mapping[str, Any]) -> set[str]:
    normalized = normalize_context_snapshot(raw_snapshot)
    entries = normalized.get("intent_resolution", {}).get("intent_catalog", [])
    return {
        str(concept.get("concept_name")).strip().casefold()
        for entry in entries if isinstance(entry, Mapping)
        for rule in (entry.get("rules") or []) if isinstance(rule, Mapping)
        for concept in (rule.get("concepts") or []) if isinstance(concept, Mapping)
        and isinstance(concept.get("concept_name"), str)
        and concept["concept_name"].strip()
    }


def load_role_map(path: Path) -> dict[str, list[str]]:
    data = _read_json(path, code="ROLE_MAP")
    if (
        not isinstance(data, Mapping)
        or data.get("contract") != ROLE_FILE_CONTRACT
        or not isinstance(data.get("role_bindings"), Mapping)
        or not data["role_bindings"]
    ):
        raise CandidateError("ROLE_MAP_INVALID")
    bindings: dict[str, list[str]] = {}
    for role, names in data["role_bindings"].items():
        if not isinstance(role, str) or not isinstance(names, list) or not names:
            raise CandidateError("ROLE_MAP_INVALID")
        if any(not isinstance(name, str) or not name.strip() for name in names):
            raise CandidateError("ROLE_MAP_INVALID")
        bindings[role] = [name.strip() for name in names]
    return bindings


def restrict_to_catalog(
    bindings: Mapping[str, Sequence[str]],
    raw_snapshot: Mapping[str, Any],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Drop concept names this catalog does not declare; report them.

    A role whose every concept is absent is dropped entirely: the planner then
    fails closed for that role instead of guessing a meaning.
    """
    known = _catalog_concepts(raw_snapshot)
    kept: dict[str, list[str]] = {}
    dropped: dict[str, list[str]] = {}
    for role, names in bindings.items():
        present = [n for n in names if n.strip().casefold() in known]
        absent = [n for n in names if n.strip().casefold() not in known]
        if present:
            kept[role] = present
        if absent:
            dropped[role] = sorted(absent)
    return kept, dropped


def prepare_candidate(
    *,
    raw_snapshot: Mapping[str, Any],
    expected_fingerprint: str,
    candidate_version: str,
    role_bindings: Mapping[str, Sequence[str]],
    drop_absent_concepts: bool,
    questions: Sequence[str] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    dropped: dict[str, list[str]] = {}
    bindings = {role: list(names) for role, names in role_bindings.items()}
    if drop_absent_concepts:
        bindings, dropped = restrict_to_catalog(bindings, raw_snapshot)
        if not bindings:
            raise CandidateError("NO_ROLE_CONCEPT_IN_CATALOG")
    try:
        prepared = prepare_role_migration(
            raw_snapshot,
            candidate_version=candidate_version,
            role_bindings=bindings,
            expected_source_fingerprint=expected_fingerprint,
        )
    except SemanticRoleMigrationRefused as exc:
        raise CandidateError("PREPARE_REFUSED:" + str(exc)) from exc

    report: dict[str, Any] = {
        "status": prepared["status"],
        "activation": "NOT_AUTHORIZED",
        "source_version": prepared["source"]["version"],
        "source_fingerprint": prepared["source"]["fingerprint"],
        "candidate_version": prepared["candidate"]["version"],
        "candidate_fingerprint": prepared["candidate"]["fingerprint"],
        "applied_roles": {r: sorted(n) for r, n in sorted(bindings.items())},
        "dropped_absent_concepts": dropped,
        "question_audit": None,
    }
    if questions:
        try:
            report["question_audit"] = audit_role_migration_questions(
                prepared, list(questions)
            )
        except SemanticRoleMigrationRefused as exc:
            raise CandidateError("AUDIT_REFUSED:" + str(exc)) from exc
    return prepared["candidate_raw"], report


def _export(args: argparse.Namespace) -> int:
    import psycopg
    from psycopg.rows import dict_row

    from app.adapters.postgres.context_repository import (
        render_versioned_context_sql,
    )

    dsn = os.environ.get("POSTGRES_DSN", "").strip()
    if not dsn:
        raise CandidateError("POSTGRES_DSN_MISSING")
    sql = render_versioned_context_sql(context_schema=args.context_schema)
    try:
        with psycopg.connect(
            dsn, connect_timeout=10, row_factory=dict_row
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(sql, {"agent_version": args.semantic_agent_version})
                row = cursor.fetchone()
            connection.rollback()
    except psycopg.Error as exc:
        raise CandidateError("EXPORT_QUERY_FAILED") from exc
    if row is None:
        raise CandidateError("EXPORT_VERSION_NOT_FOUND")
    raw = json.loads(json.dumps(dict(row), default=str))
    normalized = normalize_context_snapshot(raw)
    _write_private_json(Path(args.output), raw)
    print("CONCEPT_ROLES_EXPORT=PASS")
    print("CONCEPT_ROLES_SOURCE_VERSION=" + normalized["version"])
    print("CONCEPT_ROLES_SOURCE_FINGERPRINT=" + normalized["fingerprint"])
    return 0


def _prepare(args: argparse.Namespace) -> int:
    raw = _read_json(Path(args.source), code="SOURCE")
    if not isinstance(raw, Mapping):
        raise CandidateError("SOURCE_INVALID")
    questions = None
    if args.questions:
        text = Path(args.questions).read_text(encoding="utf-8")
        questions = [line.strip() for line in text.splitlines() if line.strip()]
    candidate_raw, report = prepare_candidate(
        raw_snapshot=raw,
        expected_fingerprint=args.expected_fingerprint,
        candidate_version=args.candidate_version,
        role_bindings=load_role_map(Path(args.roles)),
        drop_absent_concepts=args.drop_absent_concepts,
        questions=questions,
    )
    out = Path(args.output_dir)
    _write_private_json(out / "candidate-raw-snapshot.json", candidate_raw)
    _write_private_json(out / "candidate-report.json", report)
    print("CONCEPT_ROLES_PREPARE=" + report["status"])
    print("CONCEPT_ROLES_CANDIDATE_VERSION=" + report["candidate_version"])
    print("CONCEPT_ROLES_CANDIDATE_FINGERPRINT=" + report["candidate_fingerprint"])
    print("CONCEPT_ROLES_ACTIVATION=NOT_AUTHORIZED")
    audit = report["question_audit"]
    if isinstance(audit, Mapping):
        print("CONCEPT_ROLES_AUDIT=" + str(audit.get("status")))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export")
    exp.add_argument("--semantic-agent-version", required=True)
    exp.add_argument("--context-schema", default="public")
    exp.add_argument("--output", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--source", required=True)
    prep.add_argument("--expected-fingerprint", required=True)
    prep.add_argument("--candidate-version", required=True)
    prep.add_argument("--roles", required=True)
    prep.add_argument("--questions")
    prep.add_argument("--drop-absent-concepts", action="store_true")
    prep.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    try:
        return _export(args) if args.command == "export" else _prepare(args)
    except CandidateError as exc:
        print("CONCEPT_ROLES_ERROR=" + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
