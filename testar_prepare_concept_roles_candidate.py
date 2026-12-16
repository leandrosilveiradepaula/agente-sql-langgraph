"""Offline tests for scripts/operations/prepare_concept_roles_candidate.py.

No network, database, LLM, benchmark or SQL. Uses the generic normalizer fixture.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path

from app.domain.context_normalizer import normalize_context_snapshot
from scripts.operations.prepare_concept_roles_candidate import (
    CandidateError,
    load_role_map,
    main,
    prepare_candidate,
    restrict_to_catalog,
)
from testar_context_normalizer import _raw_snapshot


def _fingerprint(raw):
    return normalize_context_snapshot(raw)["fingerprint"]


def test_restrict_drops_absent_concepts_and_reports_them() -> None:
    raw = _raw_snapshot()
    kept, dropped = restrict_to_catalog(
        {"grouping": ["first_concept", "absent_concept"], "metric": ["nope"]}, raw
    )
    assert kept == {"grouping": ["first_concept"]}
    assert dropped == {"grouping": ["absent_concept"], "metric": ["nope"]}


def test_prepare_produces_candidate_without_mutating_source() -> None:
    raw = _raw_snapshot()
    before = json.dumps(raw, sort_keys=True)
    candidate, report = prepare_candidate(
        raw_snapshot=raw,
        expected_fingerprint=_fingerprint(raw),
        candidate_version="context-test-v4",
        role_bindings={"grouping": ["first_concept", "absent_concept"]},
        drop_absent_concepts=True,
        questions=None,
    )
    assert json.dumps(raw, sort_keys=True) == before
    assert report["status"] == "PREPARED_NOT_ACTIVATED"
    assert report["activation"] == "NOT_AUTHORIZED"
    assert report["candidate_version"] == "context-test-v4"
    assert report["candidate_fingerprint"] != report["source_fingerprint"]
    assert report["dropped_absent_concepts"] == {"grouping": ["absent_concept"]}
    assert candidate["semantic_agent_version"] == "context-test-v4"


def test_prepare_refuses_wrong_fingerprint_and_unknown_concepts() -> None:
    raw = _raw_snapshot()
    for kwargs, code in (
        ({"expected_fingerprint": "0" * 64,
          "role_bindings": {"grouping": ["first_concept"]},
          "drop_absent_concepts": False}, "PREPARE_REFUSED:source_fingerprint_mismatch"),
        ({"expected_fingerprint": _fingerprint(raw),
          "role_bindings": {"grouping": ["absent_concept"]},
          "drop_absent_concepts": False}, "PREPARE_REFUSED:"),
        ({"expected_fingerprint": _fingerprint(raw),
          "role_bindings": {"grouping": ["absent_concept"]},
          "drop_absent_concepts": True}, "NO_ROLE_CONCEPT_IN_CATALOG"),
    ):
        try:
            prepare_candidate(raw_snapshot=raw, candidate_version="context-test-v4",
                              questions=None, **kwargs)
        except CandidateError as exc:
            assert str(exc).startswith(code), (code, str(exc))
        else:
            raise AssertionError("expected refusal " + code)


def test_role_map_contract_and_versioned_legacy_map() -> None:
    root = Path(__file__).resolve().parent
    bindings = load_role_map(root / "semantic_context" / "concept_roles_legacy_equivalent_v1.json")
    assert set(bindings) == {"grouping", "operation", "metric", "period"}
    with tempfile.TemporaryDirectory() as tmp:
        bad = Path(tmp) / "bad.json"
        bad.write_text(json.dumps({"contract": "other", "role_bindings": {}}), encoding="utf-8")
        try:
            load_role_map(bad)
        except CandidateError as exc:
            assert str(exc) == "ROLE_MAP_INVALID"
        else:
            raise AssertionError("expected ROLE_MAP_INVALID")


def test_cli_prepare_writes_private_files_and_never_overwrites() -> None:
    raw = _raw_snapshot()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        source = tmp_path / "source.json"
        source.write_text(json.dumps(raw), encoding="utf-8")
        roles = tmp_path / "roles.json"
        roles.write_text(json.dumps({"contract": "concept-roles-map-v1",
                                     "role_bindings": {"grouping": ["first_concept"]}}),
                         encoding="utf-8")
        out = tmp_path / "out"
        args = ["prepare", "--source", str(source), "--expected-fingerprint",
                _fingerprint(raw), "--candidate-version", "context-test-v4",
                "--roles", str(roles), "--output-dir", str(out)]
        assert main(args) == 0
        report = json.loads((out / "candidate-report.json").read_text(encoding="utf-8"))
        assert report["activation"] == "NOT_AUTHORIZED"
        if os.name == "posix":
            mode = stat.S_IMODE((out / "candidate-raw-snapshot.json").stat().st_mode)
            assert mode == 0o600, oct(mode)
        assert main(args) == 2  # existing output is never overwritten


def main_tests() -> None:
    tests = [
        test_restrict_drops_absent_concepts_and_reports_them,
        test_prepare_produces_candidate_without_mutating_source,
        test_prepare_refuses_wrong_fingerprint_and_unknown_concepts,
        test_role_map_contract_and_versioned_legacy_map,
        test_cli_prepare_writes_private_files_and_never_overwrites,
    ]
    for i, test in enumerate(tests, 1):
        test()
        print(f"TESTE {i} - {test.__name__}: OK")


if __name__ == "__main__":
    main_tests()
