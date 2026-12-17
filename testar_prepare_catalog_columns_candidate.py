"""Offline tests for scripts/operations/prepare_catalog_columns_candidate.py.

No network, database, LLM, benchmark or SQL. Uses the generic normalizer fixture.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path

from app.domain.context_normalizer import normalize_context_snapshot
from scripts.operations.prepare_catalog_columns_candidate import (
    PHYSICAL_CONTRACT,
    CatalogColumnsError,
    apply_columns,
    catalog_tables,
    group_physical_rows,
    main,
)
from testar_context_normalizer import _raw_snapshot


def _fingerprint(raw):
    return normalize_context_snapshot(raw)["fingerprint"]


def _rows(*names):
    return [
        {"table_schema": "schema_test", "table_name": "table_test",
         "column_name": name, "data_type": "text"}
        for name in names
    ]


def _physical(*names):
    return group_physical_rows(_rows(*names), [("schema_test", "table_test")])


def _expect(code, fn):
    try:
        fn()
    except CatalogColumnsError as exc:
        assert str(exc).startswith(code), (code, str(exc))
    else:
        raise AssertionError("expected refusal " + code)


def test_catalog_tables_lists_declared_tables_only() -> None:
    assert catalog_tables(_raw_snapshot()) == [("schema_test", "table_test")]


def test_group_rows_refuses_out_of_scope_and_duplicates() -> None:
    physical = _physical("id", "value", "event_date", "label")
    assert physical["contract"] == PHYSICAL_CONTRACT
    assert [c["name"] for c in physical["tables"][0]["columns"]] == [
        "id", "value", "event_date", "label"]
    other = [{"table_schema": "schema_test", "table_name": "other",
              "column_name": "x", "data_type": "text"}]
    _expect("PHYSICAL_ROW_OUT_OF_SCOPE",
            lambda: group_physical_rows(other, [("schema_test", "table_test")]))
    _expect("PHYSICAL_ROW_OUT_OF_SCOPE",
            lambda: group_physical_rows(_rows("bad name"), [("schema_test", "table_test")]))
    _expect("PHYSICAL_COLUMN_DUPLICATE",
            lambda: group_physical_rows(_rows("id", "id"), [("schema_test", "table_test")]))


def test_apply_versions_columns_without_other_changes() -> None:
    raw = _raw_snapshot()
    before = json.dumps(raw, sort_keys=True)
    candidate, report = apply_columns(
        raw_snapshot=raw,
        expected_fingerprint=_fingerprint(raw),
        candidate_version="context-test-cols1",
        physical=_physical("id", "value", "event_date", "label"),
    )
    assert json.dumps(raw, sort_keys=True) == before
    assert report["status"] == "PREPARED_NOT_ACTIVATED"
    assert report["activation"] == "NOT_AUTHORIZED"
    assert report["candidate_version"] == "context-test-cols1"
    assert report["candidate_fingerprint"] != report["source_fingerprint"]
    assert report["tables_with_columns"] == 1 and report["column_count"] == 4
    normalized = normalize_context_snapshot(candidate)
    names = [c["name"] for c in normalized["table_catalog"][0]["columns"]]
    assert names == ["id", "value", "event_date", "label"]


def test_apply_refusals() -> None:
    raw = _raw_snapshot()
    fp = _fingerprint(raw)
    good = _physical("id", "value", "event_date")

    def run(**overrides):
        kwargs = {"raw_snapshot": raw, "expected_fingerprint": fp,
                  "candidate_version": "context-test-cols1", "physical": good}
        kwargs.update(overrides)
        return lambda: apply_columns(**kwargs)

    _expect("SOURCE_FINGERPRINT_MISMATCH", run(expected_fingerprint="0" * 64))
    _expect("VERSION_NOT_ADVANCED",
            run(candidate_version=normalize_context_snapshot(raw)["version"]))
    _expect("PHYSICAL_FILE_INVALID", run(physical={"contract": "other", "tables": []}))
    _expect("PHYSICAL_TABLE_MISSING:schema_test.table_test",
            run(physical={"contract": PHYSICAL_CONTRACT, "tables": []}))
    _expect("DECLARED_COLUMN_NOT_PHYSICAL", run(physical=_physical("id", "value")))
    declared = json.loads(json.dumps(raw))
    declared["catalogo"][0]["columns"] = [{"name": "id", "data_type": "text"}]
    _expect("SOURCE_ALREADY_DECLARES_COLUMNS",
            run(raw_snapshot=declared, expected_fingerprint=_fingerprint(declared)))


def test_cli_apply_writes_private_files_and_never_overwrites() -> None:
    raw = _raw_snapshot()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        source = tmp_path / "source.json"
        source.write_text(json.dumps(raw), encoding="utf-8")
        physical = tmp_path / "physical.json"
        physical.write_text(json.dumps(_physical("id", "value", "event_date")),
                            encoding="utf-8")
        out = tmp_path / "out"
        args = ["apply", "--source", str(source), "--physical", str(physical),
                "--expected-fingerprint", _fingerprint(raw),
                "--candidate-version", "context-test-cols1", "--output-dir", str(out)]
        assert main(args) == 0
        report = json.loads((out / "candidate-report.json").read_text(encoding="utf-8"))
        assert report["activation"] == "NOT_AUTHORIZED"
        if os.name == "posix":
            mode = stat.S_IMODE((out / "candidate-raw-snapshot.json").stat().st_mode)
            assert mode == 0o600, oct(mode)
        assert main(args) == 2  # existing output is never overwritten


def test_cli_physical_requires_dsn_from_environment() -> None:
    raw = _raw_snapshot()
    saved = os.environ.pop("POSTGRES_DSN", None)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.json"
            source.write_text(json.dumps(raw), encoding="utf-8")
            assert main(["physical", "--source", str(source),
                         "--output", str(Path(tmp) / "p.json")]) == 2
    finally:
        if saved is not None:
            os.environ["POSTGRES_DSN"] = saved


def main_tests() -> None:
    tests = [
        test_catalog_tables_lists_declared_tables_only,
        test_group_rows_refuses_out_of_scope_and_duplicates,
        test_apply_versions_columns_without_other_changes,
        test_apply_refusals,
        test_cli_apply_writes_private_files_and_never_overwrites,
        test_cli_physical_requires_dsn_from_environment,
    ]
    for i, test in enumerate(tests, 1):
        test()
        print(f"TESTE {i} - {test.__name__}: OK")


if __name__ == "__main__":
    main_tests()
