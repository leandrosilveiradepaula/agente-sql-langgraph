"""Reporting classifications (e.g. DRE lines) are tenant data, not engine shape.

Offline. No network, database, LLM or benchmark.
"""
from __future__ import annotations

import copy
from pathlib import Path

from app.domain.context_normalizer import normalize_context_snapshot
from app.domain.planner import _project_dre_mappings
from testar_context_normalizer import _raw_snapshot

ROOT = Path(__file__).resolve().parent
_LEGACY_COLUMNS = (
    "dre_code", "nivel_1_bi", "is_revenue", "is_deduction", "is_cost",
    "is_opex", "is_financial_result",
)
_ENGINE_FILES = (
    "app/domain/planner.py",
    "app/domain/planning.py",
    "app/domain/sql_generation.py",
    "app/domain/context.py",
)


def _project(records):
    return _project_dre_mappings(
        records,
        intent_name="intent_test",
        table_names={"schema_test.table_test"},
        bare_table_names={"table_test"},
        selected_columns={"value"},
    )


def test_engine_files_do_not_name_legacy_classification_columns() -> None:
    for relative in _ENGINE_FILES:
        text = (ROOT / relative).read_text(encoding="utf-8")
        found = [name for name in _LEGACY_COLUMNS if name in text]
        assert not found, (relative, found)


def test_projection_passes_any_tenant_shape_through() -> None:
    records = [
        {"line_key": "B", "label": "Segunda", "flags": {"kind": "x"},
         "sql_filter_hint": {"table": "schema_test.table_test"}, "sort_order": 2},
        {"line_key": "A", "label": "Primeira", "weight": 3,
         "sql_filter_hint": {"column": "value"}, "sort_order": 1},
        {"line_key": "Z", "sql_filter_hint": {"table": "other.table"}, "sort_order": 0},
    ]
    projected, diagnostic = _project(copy.deepcopy(records))
    assert [p["line_key"] for p in projected] == ["A", "B"]
    assert projected[0]["weight"] == 3 and projected[0]["selection_reasons"] == ["hint_column"]
    assert projected[1]["flags"] == {"kind": "x"}
    assert projected[1]["selection_reasons"] == ["hint_table"]
    assert diagnostic["included_count"] == 2


def test_equal_sort_order_keeps_context_order() -> None:
    hint = {"table": "schema_test.table_test"}
    records = [{"k": name, "sql_filter_hint": hint, "sort_order": 1} for name in "cab"]
    projected, _ = _project(records)
    assert [p["k"] for p in projected] == ["c", "a", "b"]


def test_normalizer_keeps_unknown_classification_fields() -> None:
    raw = _raw_snapshot()
    raw["dre"] = [{"line_key": " L1 ", "custom": {"a": 1}, "sort_order": "3"}]
    item = normalize_context_snapshot(raw)["dre_mappings"][0]
    assert item["line_key"] == " L1 "  # tenant field kept as provided
    assert item["custom"] == {"a": 1}
    assert item["sort_order"] == 3
    assert not set(_LEGACY_COLUMNS) & set(item)  # no legacy fields injected


def main_tests() -> None:
    tests = [
        test_engine_files_do_not_name_legacy_classification_columns,
        test_projection_passes_any_tenant_shape_through,
        test_equal_sort_order_keeps_context_order,
        test_normalizer_keeps_unknown_classification_fields,
    ]
    for i, test in enumerate(tests, 1):
        test()
        print(f"TESTE {i} - {test.__name__}: OK")


if __name__ == "__main__":
    main_tests()
