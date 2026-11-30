"""Synthetic-only tests for the private G5 mapping proposals (no provider or DB)."""
from __future__ import annotations
import hashlib
import json
from copy import deepcopy

from scripts.operations.g5_financial_crosswalk_review import FinancialReviewBlocked
from scripts.operations.g5_prepare_semantic_mapping_proposals import proposal


def fixture(alternate=False, include_dre=True):
    version = hashlib.sha256(("version-b" if alternate else "version-a").encode()).hexdigest()
    schema, fact, key, metric, day = (
        ("previous_b", "events", "event_key", "quantity", "event_day") if alternate else
        ("previous_a", "entries", "entry_id", "amount", "booked_date")
    )
    target = "target_b" if alternate else "target_a"
    roles = {"rules": "definition_rows", "entities": "alias_rows", "table_catalog": "relation_rows"}
    groups = {
        "definition_rows": [
            {"is_active": "true", "rule_group": "generic", "rule_name": "fixture_rule",
             "applies_to_intents": '["fixture_intent"]', "severity": "info", "priority": "10",
             "rule_content": "QUARANTINED_RULE_BODY", "validation_hint": "QUARANTINED_VALIDATION"},
            {"is_active": "false", "rule_group": "generic", "rule_name": "inactive_fixture",
             "applies_to_intents": '[]', "severity": "info", "priority": "20",
             "rule_content": "INACTIVE_PRIVATE_RULE", "validation_hint": ""},
        ],
        "alias_rows": [
            {"is_active": "t", "entity_type": "fixture_type", "user_term": "fixture",
             "canonical_value": "fixture_value", "priority": "5", "target_table": fact,
             "target_column": metric, "sql_filter_hint": "QUARANTINED_SQL_HINT",
             "business_rule": "QUARANTINED_BUSINESS_RULE"},
        ],
        "relation_rows": [
            {"is_allowed": "true", "table_name": fact, "schema_name": schema,
             "table_type": "fact", "description": "Synthetic data", "grain": "one record",
             "primary_key": key, "key_columns": json.dumps([key]),
             "metric_columns": json.dumps([metric]), "date_columns": json.dumps([day]),
             "priority": "1", "join_rules": "QUARANTINED_JOIN_RULES", "ai_hint": "QUARANTINED_AI_HINT"},
        ],
    }
    if include_dre:
        roles["dre_mappings"] = "mapping_rows"
        groups["mapping_rows"] = [
            {"is_active": "true", "dre_code": "X", "nivel_1_bi": "synthetic",
             "business_description": "Synthetic classification", "category": "fixture",
             "sign_convention": "literal-source-sign", "is_revenue": "true",
             "is_deduction": "false", "is_cost": "false", "is_opex": "false",
             "is_financial_result": "false", "sort_order": "2", "sql_filter_hint": "QUARANTINED_DRE_HINT"},
        ]
    rows = [[target,fact,key,"int8"],[target,fact,metric,"numeric"],[target,fact,day,"date"],
            ["incomplete",fact,key,"int8"]]
    p3 = json.dumps({"contract":"p3-metadata-snapshot-v1","sql_executed":False,
                     "llm_calls":0,"physical":rows}).encode()
    collections = {}
    hints = []
    for collection, items in groups.items():
        collections[collection] = []
        for i, fields in enumerate(items):
            digest=hashlib.sha256((version+collection+str(i)).encode()).hexdigest()
            collections[collection].append({"source_row_sha256":digest,"source_fields_unreviewed":fields})
            if collection in ("relation_rows","alias_rows"):
                hints.append({"collection":collection,"source_record_sha256":digest,
                              "source_version_sha256":version,"accounting_equivalence":"NOT_ATTESTED",
                              "source_table_ref":fact,"source_column_ref":metric if collection=="alias_rows" else None})
    packet = {
        "origin":{"source_version_sha256":version,"p3_snapshot_sha256":hashlib.sha256(p3).hexdigest()},
        "status":"QUARANTINED_SOURCE_EVIDENCE_UNAPPROVED","financial_semantics_equivalence":"NOT_ATTESTED",
        "historical_sql_patterns_excluded":True,"can_import_into_semantic_catalog":False,
        "can_use_as_llm_or_planner_context":False,"can_execute_financial_sql":False,
        "collections":collections,"row_counts":{c:len(v) for c,v in collections.items()},
        "physical_identifier_hints_unapproved":hints,
    }
    return packet,p3,roles


def rehash(packet, p3):
    changed = deepcopy(packet)
    changed["origin"]["p3_snapshot_sha256"] = hashlib.sha256(p3).hexdigest()
    return changed


def test_two_materially_different_contexts_and_optional_dre():
    for alternate in (False,True):
        packet,p3,roles=fixture(alternate=alternate,include_dre=not alternate)
        result=proposal(packet,p3,roles)
        counts=result["counts"]
        assert counts["records"]==sum(packet["row_counts"].values())
        assert counts["inactive_records"]==1
        assert counts["physical_references"]==2
        assert counts["table_shape_unique"]==counts["alias_shape_unique"]==1
        assert result["accounting_approved"] is False
        assert result["generator_context_eligible"] is False
        assert result["query_patterns_included"] is False
        for record in result["records"]:
            assert record["classification"]=="UNRESOLVED"
            assert record["selected_destination"] is None
            assert record.get("selected_physical_binding") is None
        # Free text and raw SQL hints remain in original custody, never copied.
        assert "QUARANTINED_" not in json.dumps(result)
        assert "query_patterns" not in roles


def test_ambiguous_and_incompatible_tables_never_selected():
    packet,p3,roles=fixture()
    data=json.loads(p3)
    full=data["physical"][:3]
    data["physical"].extend([["second",*row[1:]] for row in full])
    raw=json.dumps(data).encode()
    r=proposal(rehash(packet,raw),raw,roles)
    assert r["counts"]["table_shape_ambiguous"]==1
    assert r["counts"]["alias_shape_ambiguous"]==1
    table=next(x for x in r["records"] if x["candidate_destination_collection"]=="table_catalog")
    assert len(table["full_shape_candidates_unapproved"])==2
    assert table["selected_physical_binding"] is None
    data["physical"][1][3]="text"
    data["physical"][-2][3]="text"
    raw=json.dumps(data).encode()
    r=proposal(rehash(packet,raw),raw,roles)
    assert r["counts"]["table_shape_missing"]==1
    assert r["counts"]["alias_shape_missing"]==1


def test_unknown_collection_tampered_snapshot_and_malformed_declaration_fail_closed():
    packet,p3,roles=fixture()
    broken=deepcopy(packet)
    broken["collections"]["relation_rows"][0]["source_fields_unreviewed"]["key_columns"]='["not a column"]'
    for args in ((packet,p3+b" ",roles),(packet,p3,{**roles,"rules":"unknown"}),
                 (broken,p3,roles),(packet,p3,{**roles,"query_patterns":"historical"})):
        try:
            proposal(*args)
        except (FinancialReviewBlocked,ValueError):
            continue
        raise AssertionError("untrusted mapping proposal accepted")



def test_private_item_rederives_proposal_and_rejects_tampering():
    import os
    if os.name != "posix":
        return
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from scripts.operations.g5_owner_review_http_contract import PrivateG5OwnerReviewService
    packet,p3,roles=fixture()
    candidate=proposal(packet,p3,roles)
    state={"packet_plaintext_sha256": "a"*64}
    candidate["packet_plaintext_sha256"]=state["packet_plaintext_sha256"]
    ref=candidate["records"][0]
    item={"collection":ref["source_collection"],"source_row_sha256":ref["source_row_sha256"]}
    with TemporaryDirectory() as folder:
        root=Path(folder)
        root.chmod(0o700)
        p3file=root/"p3.json"
        p3file.write_bytes(p3)
        p3file.chmod(0o600)
        out=root/"g5-semantic-mapping-proposal-unapproved-v1.json"
        svc=PrivateG5OwnerReviewService(SimpleNamespace(packet=root/"packet.json",p3=p3file))
        assert svc._proposal_item(packet,state,item) is None
        out.write_text(json.dumps(candidate))
        out.chmod(0o600)
        assert svc._proposal_item(packet,state,item)==ref
        candidate["records"][0]["accounting_approved"]=True
        out.write_text(json.dumps(candidate))
        try:
            svc._proposal_item(packet,state,item)
        except FinancialReviewBlocked:
            return
        raise AssertionError("modified mapping proposal accepted")



def test_postgres_identifier_fold_is_only_a_candidate_and_preserves_exact_contract():
    for alternate in (False, True):
        packet,p3,roles=fixture(alternate=alternate,include_dre=not alternate)
        table=packet["collections"]["relation_rows"][0]["source_fields_unreviewed"]
        alias=packet["collections"]["alias_rows"][0]["source_fields_unreviewed"]
        original=alias["target_column"]
        source=original.upper()
        alias["target_column"]=source
        table["metric_columns"]=json.dumps([source])
        for hint in packet["physical_identifier_hints_unapproved"]:
            if hint["collection"]=="alias_rows":
                hint["source_column_ref"]=source
        exact=proposal(packet,p3,roles)
        assert "identifier_policy" not in exact
        assert exact["counts"]["table_shape_missing"]==1
        assert exact["counts"]["alias_shape_missing"]==1
        extended=proposal(packet,p3,roles,identifier_policy="postgres_unquoted_lowercase_candidate")
        counts=extended["identifier_reconciliation_counts"]
        assert counts["table_new_unique"]==counts["alias_new_unique"]==1
        assert extended["counts"]==exact["counts"]
        row=next(r for r in extended["records"] if r["candidate_destination_collection"]=="entities")
        options=row["identifier_reconciliation_unapproved"]
        assert options["candidate_bindings"][0]["target_column"]==original
        assert options["candidate_bindings"][0]["requires_identifier_case_review"] is True
        assert options["selected_physical_binding"] is None
        assert options["accounting_approved"] is False
        # Both quoted and unquoted spellings exist: do not choose between them.
        physical=json.loads(p3)
        schema,relation=physical["physical"][0][:2]
        physical["physical"].append([schema,relation,source,"numeric"])
        raw=json.dumps(physical).encode()
        ambiguous=proposal(rehash(packet,raw),raw,roles,identifier_policy="postgres_unquoted_lowercase_candidate")
        assert ambiguous["identifier_reconciliation_counts"]["table_missing"]==1
        assert ambiguous["identifier_reconciliation_counts"]["alias_missing"]==1
        rec=next(r for r in ambiguous["records"] if r["candidate_destination_collection"]=="table_catalog")
        assert any(source in o["ambiguous_declared_columns"] for o in rec["identifier_reconciliation_unapproved"]["options"])
        # Two distinct source declarations must not silently collapse to one column.
        table["metric_columns"]=json.dumps([original,source])
        collision=proposal(packet,p3,roles,identifier_policy="postgres_unquoted_lowercase_candidate")
        assert collision["identifier_reconciliation_counts"]["table_missing"]==1
        rec=next(r for r in collision["records"] if r["candidate_destination_collection"]=="table_catalog")
        assert any(original in o["colliding_physical_columns"] for o in rec["identifier_reconciliation_unapproved"]["options"])


def test_missing_column_is_not_resolved_by_another_table_or_incompatible_type():
    packet,p3,roles=fixture()
    physical=json.loads(p3)
    source=packet["collections"]["alias_rows"][0]["source_fields_unreviewed"]
    col=source["target_column"]
    for row in physical["physical"]:
        if row[2]==col:
            row[3]="text"
    physical["physical"].append(["other_schema","unrelated_table",col,"numeric"])
    raw=json.dumps(physical).encode()
    r=proposal(rehash(packet,raw),raw,roles,identifier_policy="postgres_unquoted_lowercase_candidate")
    assert r["identifier_reconciliation_counts"]["table_missing"]==1
    assert r["identifier_reconciliation_counts"]["alias_missing"]==1
    assert r["generator_context_eligible"] is False



def test_declared_join_endpoints_need_physical_types_and_never_infer_cardinality():
    packet,p3,roles=fixture()
    raw=packet["collections"]["relation_rows"][0]["source_fields_unreviewed"]
    origin=raw["table_name"]
    key=raw["primary_key"]
    source_schema=raw["schema_name"]
    raw["join_rules"]=json.dumps([
        {"join_to":"lookup_fixture","condition":f"x.{key} = y.lookup_key"},
        {"join_to":"lookup_fixture","condition":f"x.{key} = y.lookup_key OR 1=1"},
    ])
    other=deepcopy(raw)
    other.update(table_name="lookup_fixture",table_type="dimension",primary_key="lookup_key",
        key_columns='["lookup_key"]',metric_columns="[]",date_columns="[]",join_rules="[]")
    ref=hashlib.sha256(b"synthetic lookup relation").hexdigest()
    packet["collections"]["relation_rows"].append({"source_row_sha256":ref,"source_fields_unreviewed":other})
    packet["row_counts"]["relation_rows"]+=1
    packet["physical_identifier_hints_unapproved"].append({"collection":"relation_rows",
        "source_record_sha256":ref,"source_version_sha256":packet["origin"]["source_version_sha256"],
        "accounting_equivalence":"NOT_ATTESTED","source_table_ref":"lookup_fixture","source_column_ref":None})
    data=json.loads(p3)
    schema=data["physical"][0][0]
    data["physical"].append([schema,"lookup_fixture","lookup_key","int8"])
    payload=json.dumps(data).encode()
    r=proposal(rehash(packet,payload),payload,roles,identifier_policy="postgres_unquoted_lowercase_candidate",include_join_candidates=True)
    counts=r["join_reconciliation_counts"]
    assert counts["declared_joins"]==2 and counts["join_unique"]==1
    assert counts["join_full_catalog_unique"]==1 and counts["join_unparsed"]==1
    record=next(x for x in r["records"] if x["candidate_destination_collection"]=="table_catalog" and x["proposed_declarations_unapproved"]["table_name"]==origin)
    a,b=record["join_reconciliation_unapproved"]["relationships"]
    assert a["candidate_bindings"]==[{"source_table":schema+"."+origin,"source_column":key,
        "target_table":schema+".lookup_fixture","target_column":"lookup_key","data_type":"int8"}]
    assert a["cardinality"] is None and a["selected_binding"] is None
    assert not b["candidate_bindings"] and "OR 1=1" not in json.dumps(r)
    assert r["accounting_approved"] is False
    data["physical"][-1][3]="text"
    payload=json.dumps(data).encode()
    incompatible=proposal(rehash(packet,payload),payload,roles,identifier_policy="postgres_unquoted_lowercase_candidate",include_join_candidates=True)
    assert incompatible["join_reconciliation_counts"]["join_missing"]==1


if __name__ == "__main__":
    tests=sorted((name,value) for name,value in globals().items()
                 if name.startswith("test_") and callable(value))
    for name,test in tests:
        test()
        print("PASS",name)
    print("TOTAL_TESTS",len(tests))
