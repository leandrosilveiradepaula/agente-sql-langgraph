"""Offline tests for scripts/operations/prepare_structured_hints_candidate.py.

No network, database, LLM, benchmark or SQL. Generic fixture only.
"""
from __future__ import annotations

import copy
import json
import os
import stat
import tempfile
from pathlib import Path

from app.domain.context_normalizer import normalize_context_snapshot
from app.domain.planner import _project_dre_mappings
from scripts.operations.prepare_structured_hints_candidate import (
    HintsError,
    main,
    prepare_candidate,
    structure_hint,
)
from testar_context_normalizer import _raw_snapshot


def _raw():
    raw = _raw_snapshot()
    raw["catalogo"][0]["columns"] = [
        {"name": "id", "data_type": "integer"},
        {"name": "value", "data_type": "numeric"},
        {"name": "event_date", "data_type": "date"},
        {"name": "group_col", "data_type": "text"},
    ]
    base = raw["dre"][0]
    raw["dre"] = [
        dict(base, dre_code="01", sql_filter_hint="group_col = 'Alpha'", sort_order=1),
        dict(base, dre_code="02", sql_filter_hint="group_col = 'O''Beta'", sort_order=2),
        dict(base, dre_code="03", sql_filter_hint="missing_col = 'X'", sort_order=3),
        dict(base, dre_code="04", sql_filter_hint="group_col IN ('A')", sort_order=4),
        dict(base, dre_code="05", sql_filter_hint=None, sort_order=5),
    ]
    raw["context_counts"] = dict(raw["context_counts"], dre=len(raw["dre"]))
    return raw


def _fp(raw):
    return normalize_context_snapshot(raw)["fingerprint"]


def _expect(code, fn):
    try:
        fn()
    except HintsError as exc:
        assert str(exc).startswith(code), (code, str(exc))
    else:
        raise AssertionError("expected refusal " + code)


def test_structure_hint_is_literal() -> None:
    owners = {"group_col": ["s.t"], "dup": ["s.a", "s.b"]}
    hint, status = structure_hint("group_col = 'A'", owners)
    assert status == "converted"
    assert hint == {"table": "s.t", "column": "group_col", "operator": "=",
                    "value": "A", "text": "group_col = 'A'"}
    assert structure_hint("dup = 'A'", owners)[1] == "unresolved"
    assert structure_hint("group_col = 'A' OR 1=1", owners)[1] == "shape"
    assert structure_hint({"table": "s.t"}, owners)[1] == "not_text"


def test_prepare_converts_only_resolvable_hints() -> None:
    raw = _raw()
    before = json.dumps(raw, sort_keys=True)
    candidate, report = prepare_candidate(
        raw_snapshot=raw, expected_fingerprint=_fp(raw),
        candidate_version="context-test-hints1")
    assert json.dumps(raw, sort_keys=True) == before
    assert report["hints"] == {"converted": 2, "not_text": 1, "shape": 1, "unresolved": 1}
    assert report["activation"] == "NOT_AUTHORIZED"
    hints = [r["sql_filter_hint"] for r in candidate["dre"]]
    assert hints[0]["table"] == "schema_test.table_test" and hints[0]["value"] == "Alpha"
    assert hints[1]["value"] == "O'Beta"
    assert hints[2] == "missing_col = 'X'" and hints[4] is None


def test_structured_hints_reach_the_projection() -> None:
    raw = _raw()
    candidate, _ = prepare_candidate(
        raw_snapshot=raw, expected_fingerprint=_fp(raw),
        candidate_version="context-test-hints1")
    for snapshot, expected in ((raw, 0), (candidate, 2)):
        records = normalize_context_snapshot(snapshot)["dre_mappings"]
        projected, _ = _project_dre_mappings(
            records, intent_name="x", table_names={"schema_test.table_test"},
            bare_table_names={"table_test"}, selected_columns=set())
        assert len(projected) == expected


def test_prepare_refusals() -> None:
    raw = _raw()
    _expect("SOURCE_FINGERPRINT_MISMATCH", lambda: prepare_candidate(
        raw_snapshot=raw, expected_fingerprint="0" * 64, candidate_version="v2"))
    _expect("VERSION_NOT_ADVANCED", lambda: prepare_candidate(
        raw_snapshot=raw, expected_fingerprint=_fp(raw),
        candidate_version=normalize_context_snapshot(raw)["version"]))
    nothing = copy.deepcopy(raw)
    for record in nothing["dre"]:
        record["sql_filter_hint"] = None
    _expect("NOTHING_TO_CONVERT", lambda: prepare_candidate(
        raw_snapshot=nothing, expected_fingerprint=_fp(nothing), candidate_version="v2"))
    no_cols = copy.deepcopy(raw)
    no_cols["catalogo"][0].pop("columns")
    _expect("CATALOG_COLUMNS_MISSING", lambda: prepare_candidate(
        raw_snapshot=no_cols, expected_fingerprint=_fp(no_cols), candidate_version="v2"))


def test_cli_writes_private_files_and_never_overwrites() -> None:
    raw = _raw()
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "source.json"
        source.write_text(json.dumps(raw), encoding="utf-8")
        out = Path(tmp) / "out"
        args = ["--source", str(source), "--expected-fingerprint", _fp(raw),
                "--candidate-version", "context-test-hints1", "--output-dir", str(out)]
        assert main(args) == 0
        if os.name == "posix":
            mode = stat.S_IMODE((out / "candidate-raw-snapshot.json").stat().st_mode)
            assert mode == 0o600, oct(mode)
        assert main(args) == 2


def main_tests() -> None:
    tests = [
        test_structure_hint_is_literal,
        test_prepare_converts_only_resolvable_hints,
        test_structured_hints_reach_the_projection,
        test_prepare_refusals,
        test_cli_writes_private_files_and_never_overwrites,
    ]
    for i, test in enumerate(tests, 1):
        test()
        print(f"TESTE {i} - {test.__name__}: OK")


if __name__ == "__main__":
    main_tests()
