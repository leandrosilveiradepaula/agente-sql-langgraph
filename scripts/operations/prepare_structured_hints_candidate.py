"""Turn literal text filter hints into structured hints. Never activates.

Why: the planner selects a classification record (collection `dre`) only when
its `sql_filter_hint` carries structural evidence (table, column or intent).
Hints stored as free text such as `some_column = 'Value'` never match, so the
records never reach the generator.

The conversion is literal and deterministic. A hint is converted only when:
  * the whole text is exactly `<column> <op> '<value>'` with op in = <> !=;
  * `<column>` is declared in `columns` of exactly ONE catalog table.
The result keeps the original text and adds the resolved references:
  {"table": "<schema>.<table>", "column": "<column>", "operator": "<op>",
   "value": "<value>", "text": "<original>"}
Anything else (other shapes, unknown or ambiguous columns) is left untouched
and reported. No meaning is inferred and no value is invented.

Offline only: no database, no LLM, no SQL execution. Writes candidate +
report (0600) and refuses any change other than the version and the converted
hints. Publishing stays a separate, human-approved step.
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

_HINT = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]{0,62})\s*(=|<>|!=)\s*'((?:[^']|'')*)'\s*$"
)
_MAX_INPUT_BYTES = 32 * 1024 * 1024
_COLLECTIONS = {"dre": ("dre", "dre_mappings")}


class HintsError(RuntimeError):
    """Fixed-code failure; never carries context content."""


def _write_private_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise HintsError("OUTPUT_EXISTS") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")


def _read_json(path: Path) -> Any:
    try:
        if path.stat().st_size > _MAX_INPUT_BYTES:
            raise HintsError("SOURCE_TOO_LARGE")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HintsError("SOURCE_UNREADABLE") from exc


def _column_owners(normalized: Mapping[str, Any]) -> dict[str, list[str]]:
    owners: dict[str, list[str]] = {}
    for table in normalized.get("table_catalog", []):
        ref = f"{table.get('schema_name')}.{table.get('table_name')}"
        for column in table.get("columns") or []:
            name = column.get("name") if isinstance(column, Mapping) else None
            if isinstance(name, str):
                owners.setdefault(name.casefold(), []).append(ref)
    return owners


def structure_hint(text: Any, owners: Mapping[str, list[str]]) -> tuple[Any, str]:
    """Return (hint, status). Status: converted | not_text | shape | unresolved."""
    if not isinstance(text, str):
        return text, "not_text"
    match = _HINT.fullmatch(text)
    if not match:
        return text, "shape"
    column, operator, value = match.groups()
    tables = owners.get(column.casefold(), [])
    if len(tables) != 1:
        return text, "unresolved"
    return {
        "table": tables[0],
        "column": column,
        "operator": operator,
        "value": value.replace("''", "'"),
        "text": text,
    }, "converted"


def _strip_hints(normalized: Mapping[str, Any], key: str) -> dict[str, Any]:
    result = deepcopy(dict(normalized))
    result.pop("version", None)
    result.pop("fingerprint", None)
    for record in result.get(key, []):
        if isinstance(record, dict):
            record.pop("sql_filter_hint", None)
    legacy = result.get("legacy")
    if isinstance(legacy, dict):
        legacy.pop(key, None)
        legacy.pop("dre", None)
    return result


def prepare_candidate(
    *,
    raw_snapshot: Mapping[str, Any],
    expected_fingerprint: str,
    candidate_version: str,
    collection: str = "dre",
) -> tuple[dict[str, Any], dict[str, Any]]:
    if collection not in _COLLECTIONS:
        raise HintsError("COLLECTION_UNSUPPORTED")
    if (not isinstance(candidate_version, str) or not candidate_version.strip()
            or len(candidate_version) > 256):
        raise HintsError("CANDIDATE_VERSION_INVALID")
    source = normalize_context_snapshot(raw_snapshot)
    if source["fingerprint"] != expected_fingerprint:
        raise HintsError("SOURCE_FINGERPRINT_MISMATCH")
    if source["version"] == candidate_version.strip():
        raise HintsError("VERSION_NOT_ADVANCED")
    owners = _column_owners(source)
    if not owners:
        raise HintsError("CATALOG_COLUMNS_MISSING")

    candidate = deepcopy(dict(raw_snapshot))
    version_key = "semantic_agent_version" if "semantic_agent_version" in candidate else "version"
    candidate[version_key] = candidate_version.strip()
    raw_key = next((k for k in _COLLECTIONS[collection] if k in candidate), None)
    records = candidate.get(raw_key) if raw_key else None
    if not isinstance(records, list):
        raise HintsError("COLLECTION_MISSING")

    counts = {"converted": 0, "not_text": 0, "shape": 0, "unresolved": 0}
    for record in records:
        if not isinstance(record, dict):
            raise HintsError("COLLECTION_INVALID")
        hint, status = structure_hint(record.get("sql_filter_hint"), owners)
        counts[status] += 1
        if status == "converted":
            record["sql_filter_hint"] = hint
    if not counts["converted"]:
        raise HintsError("NOTHING_TO_CONVERT")

    result = normalize_context_snapshot(candidate)
    if validate_context_snapshot(result)["status"] != "valid":
        raise HintsError("CANDIDATE_CONTEXT_INVALID")
    if _strip_hints(result, "dre_mappings") != _strip_hints(source, "dre_mappings"):
        raise HintsError("UNAPPROVED_CONTEXT_CHANGES")
    report = {
        "status": "PREPARED_NOT_ACTIVATED",
        "activation": "NOT_AUTHORIZED",
        "collection": collection,
        "source_version": source["version"],
        "source_fingerprint": source["fingerprint"],
        "candidate_version": result["version"],
        "candidate_fingerprint": result["fingerprint"],
        "hints": counts,
    }
    return candidate, report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True)
    parser.add_argument("--expected-fingerprint", required=True)
    parser.add_argument("--candidate-version", required=True)
    parser.add_argument("--collection", default="dre")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    try:
        raw = _read_json(Path(args.source))
        if not isinstance(raw, Mapping):
            raise HintsError("SOURCE_INVALID")
        candidate, report = prepare_candidate(
            raw_snapshot=raw,
            expected_fingerprint=args.expected_fingerprint,
            candidate_version=args.candidate_version,
            collection=args.collection,
        )
        out = Path(args.output_dir)
        _write_private_json(out / "candidate-raw-snapshot.json", candidate)
        _write_private_json(out / "candidate-report.json", report)
    except HintsError as exc:
        print("STRUCTURED_HINTS_ERROR=" + str(exc), file=sys.stderr)
        return 2
    print("STRUCTURED_HINTS=" + report["status"])
    print("STRUCTURED_HINTS_CANDIDATE_VERSION=" + report["candidate_version"])
    print("STRUCTURED_HINTS_CANDIDATE_FINGERPRINT=" + report["candidate_fingerprint"])
    print("STRUCTURED_HINTS_COUNTS=" + json.dumps(report["hints"], sort_keys=True))
    print("STRUCTURED_HINTS_ACTIVATION=NOT_AUTHORIZED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
