"""Offline tests for scripts/operations/publish_context_candidate.py.

No network, database, LLM, benchmark or SQL execution. Generic fixture only.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path

from app.adapters.postgres.context_repository import render_versioned_context_sql
from app.domain.context_normalizer import normalize_context_snapshot
from scripts.operations.publish_context_candidate import (
    PublishError,
    main,
    plan_publication,
)
from testar_context_normalizer import _raw_snapshot


def _candidate():
    raw = _raw_snapshot()
    cand = copy.deepcopy(raw)
    cand["semantic_agent_version"] = "context-test-pub1"
    cand["catalogo"][0]["columns"] = [
        {"name": "id", "data_type": "integer"},
        {"name": "value", "data_type": "numeric"},
    ]
    return raw, cand


def _expect(code, fn):
    try:
        fn()
    except PublishError as exc:
        assert str(exc).startswith(code), (code, str(exc))
    else:
        raise AssertionError("expected refusal " + code)


def test_plan_allows_columns_and_rule_content_only() -> None:
    raw, cand = _candidate()
    rule = cand["regras"][0]
    content = rule["rule_content"]
    content = json.loads(content) if isinstance(content, str) else dict(content)
    content["extra_test_key"] = ["x"]
    rule["rule_content"] = content
    plan = plan_publication(raw, cand)
    assert len(plan["column_updates"]) == 1
    assert plan["column_updates"][0]["table_name"] == "table_test"
    assert len(plan["rule_updates"]) == 1
    assert plan["rule_updates"][0]["rule_content"]["extra_test_key"] == ["x"]


def test_plan_refuses_other_changes() -> None:
    raw, cand = _candidate()
    for mutate, code in (
        (lambda c: c["catalogo"][0].update({"grain": "outro"}),
         "UNSUPPORTED_CANDIDATE_CHANGE:catalogo"),
        (lambda c: c["catalogo"].append(dict(c["catalogo"][0], table_name="t2")),
         "UNSUPPORTED_CANDIDATE_CHANGE:catalogo"),
        (lambda c: c["regras"][0].update({"priority": 999}),
         "UNSUPPORTED_CANDIDATE_CHANGE:regras"),
        (lambda c: c["regras"].pop(), "UNSUPPORTED_CANDIDATE_CHANGE:regras"),
        (lambda c: c["entidades"].pop(), "UNSUPPORTED_CANDIDATE_CHANGE:entidades"),
        (lambda c: c["padroes"].append({"pattern_name": "novo"}),
         "UNSUPPORTED_CANDIDATE_CHANGE:padroes"),
    ):
        changed = copy.deepcopy(cand)
        mutate(changed)
        _expect(code, lambda: plan_publication(raw, changed))
    same = copy.deepcopy(raw)
    same["semantic_agent_version"] = "context-test-pub1"
    _expect("NO_CANDIDATE_CHANGE", lambda: plan_publication(raw, same))


def test_plan_allows_dre_hint_change_only() -> None:
    raw, cand = _candidate()
    cand["dre"][0]["sql_filter_hint"] = {"table": "schema_test.table_test",
                                         "column": "value", "text": "x"}
    plan = plan_publication(raw, cand)
    assert len(plan["hint_updates"]) == 1
    assert plan["hint_updates"][0]["sql_filter_hint"]["column"] == "value"
    other = copy.deepcopy(cand)
    other["dre"][0]["category"] = "outra"
    _expect("UNSUPPORTED_CANDIDATE_CHANGE:dre", lambda: plan_publication(raw, other))


def test_null_columns_keep_existing_fingerprints() -> None:
    raw = _raw_snapshot()
    with_null = copy.deepcopy(raw)
    with_null["catalogo"][0]["columns"] = None
    assert (normalize_context_snapshot(raw)["fingerprint"]
            == normalize_context_snapshot(with_null)["fingerprint"])


def test_loader_reads_optional_columns_without_requiring_field() -> None:
    sql = render_versioned_context_sql(context_schema="schema_test")
    assert "(to_jsonb(t) -> 'columns') AS columns" in sql
    assert "t.columns" not in sql


def test_cli_refuses_before_any_connection() -> None:
    raw, cand = _candidate()
    fp = normalize_context_snapshot(cand)["fingerprint"]
    saved = {k: os.environ.pop(k, None) for k in (
        "SEMANTIC_MIGRATION_POSTGRES_DSN", "POSTGRES_CONTEXT_SCHEMA", "CONFIRM_PUBLISH")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "candidate.json"
            path.write_text(json.dumps(cand), encoding="utf-8")
            base = ["--candidate", str(path), "--source-version",
                    normalize_context_snapshot(raw)["version"],
                    "--expected-source-fingerprint", "0" * 64]
            assert main(base + ["--expected-candidate-fingerprint", fp]) == 2
            os.environ["SEMANTIC_MIGRATION_POSTGRES_DSN"] = "postgresql://invalid.invalid/x"
            os.environ["POSTGRES_CONTEXT_SCHEMA"] = "schema_test"
            # wrong candidate fingerprint and missing confirmation fail offline
            assert main(base + ["--expected-candidate-fingerprint", "1" * 64]) == 2
            assert main(base + ["--expected-candidate-fingerprint", fp]) == 2
    finally:
        for key, value in saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value


def main_tests() -> None:
    tests = [
        test_plan_allows_columns_and_rule_content_only,
        test_plan_refuses_other_changes,
        test_plan_allows_dre_hint_change_only,
        test_null_columns_keep_existing_fingerprints,
        test_loader_reads_optional_columns_without_requiring_field,
        test_cli_refuses_before_any_connection,
    ]
    for i, test in enumerate(tests, 1):
        test()
        print(f"TESTE {i} - {test.__name__}: OK")


if __name__ == "__main__":
    main_tests()
