"""Source-shaped authoring draft tests; no benchmark, DB or LLM."""
from copy import deepcopy
import hashlib
import json

from scripts.operations.g5_financial_crosswalk_review import FinancialReviewBlocked
from scripts.operations.g5_prepare_semantic_mapping_proposals import proposal
from scripts.operations.g5_prepare_canonical_authoring_draft import (
    canonical_digest, materialize, verified_node_texts,
)
from app.domain.canonical_source_boundary import (
    CanonicalSourceBoundaryError, require_structural_patterns_only,
)
from testar_g5_prepare_semantic_mapping_proposals import fixture, rehash


def workflow_fixture(code="return []"):
    nodes = [
        {"id": "test-trigger", "name": "trigger", "type": "n8n-nodes-base.webhook",
         "parameters": {}},
        {"id": "test-code", "name": "operation", "type": "n8n-nodes-base.code",
         "parameters": {"jsCode": code}},
    ]
    workflow = {
        "active": True, "versionId": "fixture-version", "activeVersionId": "fixture-version",
        "nodes": nodes, "connections": {
            "trigger": {"main": [[{"node": "operation", "type": "main", "index": 0}]]},
        },
    }
    inventory = {
        "identities_configs_bodies_and_edges_matched_baseline": True,
        "nodes": [
            {"ordinal": i, "node_id_sha256": hashlib.sha256(n["id"].encode()).hexdigest(),
             "parameter_sha256": canonical_digest(n["parameters"]),
             "node_type": n["type"].split(".")[-1],
             "source_reachability": "REACHABLE_FROM_WEBHOOK"}
            for i, n in enumerate(nodes, 1)
        ],
        "edges": [{"from": 1, "to": 2, "connection_type": "main", "source_port": 0,
                   "target_port": 0}],
    }
    return workflow, inventory


def make_inputs(alternate=False):
    packet, p3, roles = fixture(alternate=alternate, include_dre=not alternate)
    sha = canonical_digest(packet)
    draft = proposal(packet, p3, roles,
                     identifier_policy="postgres_unquoted_lowercase_candidate",
                     include_join_candidates=True)
    draft["packet_plaintext_sha256"] = sha
    workflow, inventory = workflow_fixture()
    return packet, p3, draft, workflow, inventory, sha


def blocked(fn):
    try:
        fn()
    except FinancialReviewBlocked:
        return
    raise AssertionError("unsafe authoring source accepted")


def test_two_distinct_source_layouts_remain_unapproved():
    for alternate in (False, True):
        args = make_inputs(alternate)
        result = materialize(*args)
        assert result["counts"]["source_rows"] == sum(args[0]["row_counts"].values())
        assert result["counts"]["rows_without_options"] == 0
        assert len(result["metric_scope_options_unapproved"]) == 1
        assert result["generator_context_eligible"] is False
        assert result["accounting_approved"] is False
        assert result["benchmark_used"] is False
        assert result["tenant_id"] is None and result["canonical_context_fingerprint"] is None
        assert not set(result) & {"catalogo", "table_catalog", "regras", "rules", "padroes"}
        for row in result["candidate_authoring_rows"]:
            assert row["selected_option"] is None and row["canonical_index"] is None
            assert row["classification"] == "UNRESOLVED"
            assert "QUARANTINED_" not in json.dumps(row["canonical_field_options"])
            if row["canonical_collection"] == "table_catalog":
                option = row["canonical_field_options"][0]
                assert "grain" not in option and "join_rules" not in option
                assert all(set(col) == {"name", "data_type"} for col in option["columns"])
        try:
            require_structural_patterns_only(result)
        except CanonicalSourceBoundaryError:
            pass
        else:
            raise AssertionError("review draft treated as runtime context")


def test_missing_metric_remains_blocked_with_original_dependencies():
    packet, p3, roles = fixture()
    metric = packet["collections"]["relation_rows"][0]["source_fields_unreviewed"]["metric_columns"]
    metric = json.loads(metric)[0]
    active = packet["collections"]["definition_rows"][0]
    active["source_fields_unreviewed"]["rule_content"] = "source declaration " + metric
    snapshot = json.loads(p3)
    snapshot["physical"] = [r for r in snapshot["physical"] if r[2] != metric]
    p3 = json.dumps(snapshot).encode()
    packet = rehash(packet, p3)
    sha = canonical_digest(packet)
    draft = proposal(packet, p3, roles, identifier_policy="postgres_unquoted_lowercase_candidate",
                     include_join_candidates=True)
    draft["packet_plaintext_sha256"] = sha
    workflow, inventory = workflow_fixture("const candidate = " + metric)
    result = materialize(packet, p3, draft, workflow, inventory, sha)
    assert result["counts"]["rows_without_options"] == 2
    assert not result["metric_scope_options_unapproved"]
    matches = [m for b in result["physical_option_blockers"] for m in b["missing_columns"]
               if m["legacy_column"] == metric]
    assert matches
    for m in matches:
        assert m["resolution"] == "REQUIRES_SOURCE_EVIDENCE"
        assert m["column_missing_across_inventory"] is True
        assert m["reachable_node_mentions"] == [2]
        assert m["rule_mentions_not_equivalence_proof"] == [
            {"rule_source_sha256": active["source_row_sha256"], "source_active": True}]


def test_reject_drifted_workflow_and_proposal():
    packet, p3, draft, workflow, inventory, sha = make_inputs()
    changed = deepcopy(draft)
    changed["records"][0]["selected_destination"] = {"index": 0}
    blocked(lambda: materialize(packet, p3, changed, workflow, inventory, sha))
    for mode in ("body", "edges", "version", "identity"):
        altered = deepcopy(workflow)
        if mode == "body":
            altered["nodes"][1]["parameters"]["jsCode"] = "changed"
        elif mode == "edges":
            altered["connections"] = {}
        elif mode == "version":
            altered["activeVersionId"] = "draft"
        else:
            altered["nodes"][1]["id"] = "other"
        blocked(lambda: verified_node_texts(altered, inventory))


if __name__ == "__main__":
    tests = sorted((name, fn) for name, fn in globals().items()
                   if name.startswith("test_") and callable(fn))
    for name, fn in tests:
        fn()
        print("PASS", name)
    print("TOTAL_TESTS", len(tests))
