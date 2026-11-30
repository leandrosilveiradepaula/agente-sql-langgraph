"""Prepare real, private G5-to-canonical mapping proposals, NEVER runtime context.

The collection adapter is explicitly supplied by the operator. Only exact
source declarations and P3 metadata are compared; no inferred accounting
meaning, no implicit selection, no historical question/SQL or provider call.
Output is a private review artifact, intentionally not a ContextSnapshot.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from scripts.operations.g5_financial_crosswalk_review import FinancialReviewBlocked, source_ids
from scripts.operations.g5_financial_crosswalk_review_cli import private_bytes, private_json
from scripts.operations.g5_p3_original_physical_worklist import physical_index, make_worklist
from scripts.operations.g5_targeted_financial_review_offline import (
    select_verified_seal, verify_decrypted_packet, write_private_once,
)

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\Z")
NUMERIC = frozenset(("int2", "int4", "int8", "smallint", "integer", "bigint",
                     "numeric", "decimal", "float4", "float8", "real",
                     "double precision", "money"))
TEMPORAL = frozenset(("date", "timestamp", "timestamptz",
                      "timestamp without time zone", "timestamp with time zone"))
# Field names describe the legacy metadata contract, NOT customer tables,
# columns, metrics, business terms, rules, or inferred formula semantics.
FIELDS = {
    "rules": ("rule_group", "rule_name", "applies_to_intents", "severity", "priority"),
    "entities": ("entity_type", "user_term", "canonical_value", "priority"),
    "dre_mappings": ("dre_code", "nivel_1_bi", "business_description", "category",
                     "sign_convention", "is_revenue", "is_deduction", "is_cost",
                     "is_opex", "is_financial_result", "sort_order"),
    "table_catalog": ("table_name", "schema_name", "table_type", "description",
                      "grain", "primary_key", "key_columns", "metric_columns",
                      "date_columns", "priority"),
}
WITHHELD = {
    "rules": ("rule_content", "validation_hint"),
    "entities": ("sql_filter_hint", "business_rule", "target_table", "target_column"),
    "dre_mappings": ("sql_filter_hint",),
    "table_catalog": ("join_rules", "ai_hint"),
}
BOOLEAN_FIELDS = frozenset(("is_revenue", "is_deduction", "is_cost", "is_opex", "is_financial_result"))
ARRAY_FIELDS = frozenset(("applies_to_intents", "key_columns", "metric_columns", "date_columns"))


def deny(code):
    raise FinancialReviewBlocked(code)


def bool_value(value):
    if type(value) is bool:
        return value
    if isinstance(value, str):
        if value.casefold() in ("true", "t", "1"):
            return True
        if value.casefold() in ("false", "f", "0"):
            return False
    deny("SOURCE_BOOLEAN_INVALID")


def declared_value(key, value):
    if key in BOOLEAN_FIELDS:
        return bool_value(value)
    if key in ("priority", "sort_order"):
        if type(value) is int:
            return value
        if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,10}", value):
            return int(value)
        deny("SOURCE_ORDER_INVALID")
    if key in ARRAY_FIELDS:
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
            deny("SOURCE_ARRAY_INVALID")
        return list(value)
    if value is None or isinstance(value, (str, int, bool)):
        return value
    deny("SOURCE_VALUE_INVALID")


def table_columns(fields):
    groups = {k: fields[k] for k in ("key_columns", "metric_columns", "date_columns")}
    pk = fields["primary_key"]
    if isinstance(pk, str):
        try:
            pk = json.loads(pk)
        except ValueError:
            pass
    groups["primary_key"] = [pk] if isinstance(pk, str) else pk
    if any(not isinstance(v, list) or any(not isinstance(c, str) or not IDENT.fullmatch(c)
                                          for c in v) for v in groups.values()):
        deny("SOURCE_COLUMN_DECLARATION_INVALID")
    return groups


def identifier_candidates(source, columns):
    """Only exact spelling and PostgreSQL's ASCII unquoted lowercase folding.

    The original catalog does not establish whether an identifier was quoted.
    If both spellings are physical, preserve both and require reconciliation.
    This is never a business-equivalence or rename decision.
    """
    if not isinstance(source, str) or not IDENT.fullmatch(source):
        deny("SOURCE_IDENTIFIER_INVALID")
    return sorted({name for name in (source, source.lower()) if name in columns})


def reconcile_postgres_identifiers(result, p3):
    counts = Counter()
    tables = {}
    for record in result["records"]:
        if record["candidate_destination_collection"] != "table_catalog":
            continue
        fields = record["proposed_declarations_unapproved"]
        identity = (fields["schema_name"], fields["table_name"])
        groups = table_columns(fields)
        declared = sorted(set().union(*(set(v) for v in groups.values())))
        options = []
        for (schema, name), columns in sorted(p3.items()):
            # Never infer a rename or match a different table name.
            if name != identity[1]:
                continue
            variants = {source: identifier_candidates(source, columns) for source in declared}
            missing = [source for source, choices in variants.items() if not choices]
            ambiguous = [source for source, choices in variants.items() if len(choices) > 1]
            single = {source: choices[0] for source, choices in variants.items() if len(choices) == 1}
            collisions = sorted({target for target in single.values()
                                 if list(single.values()).count(target) > 1})
            incompatible = sorted({source for field, family in (
                ("metric_columns", NUMERIC), ("date_columns", TEMPORAL),
            ) for source in groups[field] if source in single and columns[single[source]] not in family})
            missing_everywhere = [
                source for source in missing
                if not any(identifier_candidates(source, cols) for cols in p3.values())
            ]
            eligible = not (missing or ambiguous or collisions or incompatible)
            options.append({
                "qualified_table": schema + "." + name,
                "column_candidates_unapproved": variants,
                "missing_declared_columns": missing,
                "missing_across_inventory": missing_everywhere,
                "ambiguous_declared_columns": ambiguous,
                "colliding_physical_columns": collisions,
                "incompatible_type_family_columns": incompatible,
                "full_shape_candidate": eligible,
                "requires_identifier_case_review": any(source != target for source, target in single.items()),
            })
        full = [option["qualified_table"] for option in options if option["full_shape_candidate"]]
        record["identifier_reconciliation_unapproved"] = {
            "candidate_tables": full, "options": options,
            "selected_physical_binding": None, "accounting_approved": False,
        }
        tables[identity] = (record["source_active"], full)
        counts["table_unique" if len(full)==1 else "table_ambiguous" if len(full)>1 else "table_missing"] += 1
        if len(full)==1 and not record["full_shape_candidates_unapproved"]:
            counts["table_new_unique"] += 1
    for record in result["records"]:
        ref = record.get("original_physical_reference")
        if not ref or ref["column"] is None:
            continue
        source_col = ref["column"]
        enabled, allowed = tables.get((ref["schema"], ref["table"]), (False, []))
        candidates = []
        if enabled:
            for table in allowed:
                schema, name = table.split(".")
                for col in identifier_candidates(source_col, p3[(schema, name)]):
                    candidates.append({"qualified_table": table, "target_column": col,
                                       "requires_identifier_case_review": col != source_col})
        record["identifier_reconciliation_unapproved"] = {
            "candidate_bindings": candidates,
            "selected_physical_binding": None, "accounting_approved": False,
        }
        counts["alias_unique" if len(candidates)==1 else "alias_ambiguous" if len(candidates)>1 else "alias_missing"] += 1
        if len(candidates)==1 and not record["table_shape_consistent_alias_candidates_unapproved"]:
            counts["alias_new_unique"] += 1
    result["identifier_policy"] = "postgres_unquoted_lowercase_candidate"
    result["identifier_reconciliation_counts"] = dict(sorted(counts.items()))
    return result


# Recognize only an equality between two qualified ASCII identifiers.
# No SQL parser, evaluator, expression execution, arbitrary SQL, literals,
# or inference of join cardinality. The two possible alias orientations are
# enumerated, never silently chosen.
_JOIN_IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]{0,62}"
_JOIN_SIDE = rf"{_JOIN_IDENTIFIER}(?:\.{_JOIN_IDENTIFIER}){{1,2}}"
_JOIN_PAIR = re.compile(rf"\s*({_JOIN_SIDE})\s*=\s*({_JOIN_SIDE})\s*\Z")


def reconcile_declared_joins(result, packet, p3, roles):
    records = {(r["source_collection"],r["source_row_sha256"]):r for r in result["records"]}
    catalog = {}
    for record in result["records"]:
        if record["candidate_destination_collection"] == "table_catalog":
            fields = record["proposed_declarations_unapproved"]
            catalog[(fields["schema_name"],fields["table_name"])] = record
    counts = Counter()
    for source in packet["collections"][roles["table_catalog"]]:
        record = records[(roles["table_catalog"],source["source_row_sha256"])]
        fields = record["proposed_declarations_unapproved"]
        source_schema, source_table = fields["schema_name"],fields["table_name"]
        raw = source["source_fields_unreviewed"].get("join_rules")
        if isinstance(raw,str):
            try:
                raw=json.loads(raw)
            except ValueError:
                raw=None
        if not isinstance(raw,list) or len(raw)>1000:
            record["join_reconciliation_unapproved"]={"status":"UNPARSED_DECLARATION",
                "relationships":[],"accounting_approved":False}
            counts["table_join_declarations_unparsed"]+=1
            continue
        relationships=[]
        for index, decl in enumerate(raw):
            counts["declared_joins"]+=1
            entry={"source_join_index":index,"source_declaration_sha256":hashlib.sha256(
                json.dumps(decl,ensure_ascii=True,sort_keys=True,separators=(",",":")).encode()
            ).hexdigest(),"candidate_bindings":[],"full_catalog_candidate_bindings":[],
                "selected_binding":None,"cardinality":None,"accounting_approved":False}
            target=decl.get("join_to") if isinstance(decl,Mapping) else None
            condition=decl.get("condition") if isinstance(decl,Mapping) else None
            pair=_JOIN_PAIR.fullmatch(condition) if isinstance(condition,str) and len(condition)<=512 else None
            # Do not discard any extra predicate or other join semantics.
            if (not isinstance(decl,Mapping) or set(decl)!={"join_to","condition"}
                or not isinstance(target,str) or not IDENT.fullmatch(target)
                or target==source_table or pair is None):
                entry["status"]="UNSUPPORTED_DECLARATION"
                counts["join_unparsed"]+=1
                relationships.append(entry)
                continue
            other=catalog.get((source_schema,target))
            if other is None:
                entry["status"]="TARGET_CATALOG_UNRESOLVED"
                counts["join_unparsed"]+=1
                relationships.append(entry)
                continue
            sides=[s.split(".") for s in pair.groups()]
            if sides[0][:-1]==sides[1][:-1]:
                entry["status"]="QUALIFIERS_UNRESOLVED"
                counts["join_unparsed"]+=1
                relationships.append(entry)
                continue
            options=set()
            for (schema,table), columns in p3.items():
                if table!=source_table or (schema,target) not in p3:
                    continue
                for left,right in (sides,sides[::-1]):
                    # Explicit table qualifiers constrain direction; unknown
                    # aliases are not assumed to identify either side.
                    if left[-2]==target or right[-2]==source_table:
                        continue
                    if len(left)==3 and left[0]!=source_schema:
                        continue
                    if len(right)==3 and right[0]!=source_schema:
                        continue
                    a=identifier_candidates(left[-1],columns)
                    b=identifier_candidates(right[-1],p3[(schema,target)])
                    if len(a)==len(b)==1 and columns[a[0]]==p3[(schema,target)][b[0]]:
                        options.add((schema+"."+table,a[0],schema+"."+target,b[0],columns[a[0]]))
            source_full=record["identifier_reconciliation_unapproved"]["candidate_tables"]
            target_full=other["identifier_reconciliation_unapproved"]["candidate_tables"]
            for left,col,right,col2,dtype in sorted(options):
                binding={"source_table":left,"source_column":col,
                         "target_table":right,"target_column":col2,"data_type":dtype}
                entry["candidate_bindings"].append(binding)
                if (record["source_active"] and other["source_active"] and
                    left in source_full and right in target_full):
                    entry["full_catalog_candidate_bindings"].append(binding)
            entry["status"]="REVIEW_REQUIRED"
            n=len(entry["candidate_bindings"])
            m=len(entry["full_catalog_candidate_bindings"])
            counts["join_unique" if n==1 else "join_ambiguous" if n>1 else "join_missing"]+=1
            counts["join_full_catalog_unique" if m==1 else
                   "join_full_catalog_ambiguous" if m>1 else "join_full_catalog_missing"]+=1
            relationships.append(entry)
        record["join_reconciliation_unapproved"]={"status":"REVIEW_REQUIRED",
            "relationships":relationships,"accounting_approved":False}
    result["join_policy"]="declared_equality_endpoints_candidate"
    result["join_reconciliation_counts"]=dict(sorted(counts.items()))
    return result


def proposal(packet, p3_bytes, roles, *, identifier_policy="exact", include_join_candidates=False):
    expected = source_ids(packet)
    collections = packet["collections"]
    if (not isinstance(roles, Mapping) or not {"rules", "entities", "table_catalog"} <= set(roles)
        or not set(roles) <= set(FIELDS) or len(set(roles.values())) != len(roles)
        or set(roles.values()) != set(collections)):
        deny("SOURCE_ADAPTER_COLLECTIONS_INVALID")
    p3, physical_rows = physical_index(p3_bytes, packet["origin"]["p3_snapshot_sha256"])
    worklist, _ = make_worklist(packet, p3_bytes)
    by_ref = {(r["collection"], r["source_row_sha256"]): r
              for r in worklist["physical_references"]}
    counts = Counter()
    records = []
    tables = {}
    for role, collection in sorted(roles.items()):
        for row in collections[collection]:
            source = row["source_fields_unreviewed"]
            ref = (collection, row["source_row_sha256"])
            allowed_flag = "is_allowed" if role == "table_catalog" else "is_active"
            active = bool_value(source.get(allowed_flag))
            if not set(FIELDS[role]) <= set(source):
                deny("SOURCE_DECLARATIONS_MISSING")
            fields = {k: declared_value(k, source[k]) for k in FIELDS[role]}
            entry = {
                "source_collection": collection, "source_row_sha256": ref[1],
                "candidate_destination_collection": role,
                "source_active": active, "classification": "UNRESOLVED",
                "proposed_declarations_unapproved": fields,
                "fields_requiring_material_review": sorted(k for k in WITHHELD[role] if k in source),
                "selected_destination": None, "accounting_approved": False,
                "requires_human_review": True,
            }
            counts["records"] += 1
            counts["active_records" if active else "inactive_records"] += 1
            counts["candidate_" + role] += 1
            if role == "table_catalog":
                identity = (fields["schema_name"], fields["table_name"])
                if any(not isinstance(v, str) or not IDENT.fullmatch(v) for v in identity):
                    deny("SOURCE_TABLE_IDENTITY_INVALID")
                if identity in tables:
                    deny("SOURCE_TABLE_IDENTITY_DUPLICATE")
                groups = table_columns(fields)
                all_cols = set().union(*(set(v) for v in groups.values()))
                options = []
                for (schema, name), cols in sorted(p3.items()):
                    if name != identity[1]:
                        continue
                    missing = sorted(all_cols - set(cols))
                    incompatible = sorted(
                        c for c in groups["metric_columns"] if c in cols and cols[c] not in NUMERIC
                    ) + sorted(
                        c for c in groups["date_columns"] if c in cols and cols[c] not in TEMPORAL
                    )
                    options.append({
                        "qualified_table": schema + "." + name,
                        "exact_column_coverage": not missing,
                        "declared_type_families_compatible": not incompatible,
                        "missing_declared_columns": missing,
                        "incompatible_declared_columns": sorted(set(incompatible)),
                        "physical_types_unapproved": {c: cols[c] for c in sorted(all_cols & set(cols))},
                    })
                full = [o["qualified_table"] for o in options
                        if o["exact_column_coverage"] and o["declared_type_families_compatible"]]
                entry["physical_options_unapproved"] = options
                entry["full_shape_candidates_unapproved"] = full
                entry["selected_physical_binding"] = None
                counts["table_shape_unique" if len(full) == 1 else
                       "table_shape_ambiguous" if len(full) > 1 else "table_shape_missing"] += 1
                counts["declared_column_references"] += len(all_cols)
                tables[identity] = (entry, full)
            records.append(entry)
    # Link alias proposals to table proposals using the *original* source
    # identity and exact physical column name. Never auto-select an alias.
    for entry in records:
        ref = (entry["source_collection"], entry["source_row_sha256"])
        hint = by_ref.get(ref)
        if hint is None:
            continue
        counts["physical_references"] += 1
        entry["original_physical_reference"] = {
            "schema": hint["legacy_schema"], "table": hint["legacy_table"],
            "column": hint["legacy_column"],
        }
        entry["selected_physical_binding"] = None
        col = hint["legacy_column"]
        if col is None:
            continue
        literal = [option["qualified_table"] for option in hint["physical_options_not_selected"]
                   if option["legacy_column_name_exists"] is True]
        entry["literal_alias_candidates_unapproved"] = literal
        match = tables.get((hint["legacy_schema"], hint["legacy_table"]))
        compatible = sorted(set(literal) & set(match[1])) if match and match[0]["source_active"] else []
        entry["table_shape_consistent_alias_candidates_unapproved"] = compatible
        counts["alias_literal_unique" if len(literal) == 1 else
               "alias_literal_ambiguous" if len(literal) > 1 else "alias_literal_missing"] += 1
        counts["alias_shape_unique" if len(compatible) == 1 else
               "alias_shape_ambiguous" if len(compatible) > 1 else "alias_shape_missing"] += 1
    records.sort(key=lambda r: (r["source_collection"], r["source_row_sha256"]))
    if {(r["source_collection"], r["source_row_sha256"]) for r in records} != expected:
        deny("SOURCE_COVERAGE_MISMATCH")
    if counts["physical_references"] != len(by_ref):
        deny("PHYSICAL_COVERAGE_MISMATCH")
    result = {
        "contract": "private-semantic-mapping-proposal-not-a-context-v1",
        "status": "UNAPPROVED_PROPOSALS_ONLY",
        "source_version_sha256": packet["origin"]["source_version_sha256"],
        "p3_snapshot_sha256": packet["origin"]["p3_snapshot_sha256"],
        "source_roles": dict(roles), "records": records,
        "counts": dict(sorted(counts.items())), "physical_metadata_rows": physical_rows,
        "query_patterns_included": False, "benchmark_used": False,
        "accounting_approved": False, "context_activated": False,
        "generator_context_eligible": False, "financial_sql_executed": False,
    }
    if identifier_policy == "exact":
        if include_join_candidates:
            deny("JOIN_CANDIDATES_REQUIRE_EXPLICIT_IDENTIFIER_POLICY")
        return result
    if identifier_policy != "postgres_unquoted_lowercase_candidate":
        deny("SOURCE_IDENTIFIER_POLICY_UNSUPPORTED")
    result = reconcile_postgres_identifiers(result, p3)
    if include_join_candidates:
        result = reconcile_declared_joins(result, packet, p3, roles)
    return result


def prepare(*, manifest, version, packet_path, p3_path, roles, output, identifier_policy="exact", include_join_candidates=False):
    if os.name != "posix" or output.parent != packet_path.parent:
        deny("PRIVATE_PROPOSAL_LOCATION_INVALID")
    if (output.parent.is_symlink() or output.parent.stat().st_uid != os.geteuid()
        or stat.S_IMODE(output.parent.stat().st_mode) != 0o700):
        deny("PRIVATE_PROPOSAL_LOCATION_INVALID")
    seal = select_verified_seal(private_json(manifest), version)
    packet, integrity = verify_decrypted_packet(private_bytes(packet_path), seal)
    result = proposal(packet, private_bytes(p3_path, 3_000_000), roles, identifier_policy=identifier_policy, include_join_candidates=include_join_candidates)
    result["packet_plaintext_sha256"] = integrity["packet_plaintext_sha256"]
    raw = (json.dumps(result, sort_keys=True, ensure_ascii=True, separators=(",", ":"))+"\n").encode()
    if not 0 < len(raw) <= 8_000_000:
        deny("PRIVATE_PROPOSAL_SIZE_INVALID")
    write_private_once(output, raw)
    report = {"counts": result["counts"], "proposal_sha256": hashlib.sha256(raw).hexdigest(),
              "accounting_approved": False, "context_activated": False, "sql_executed": False}
    if "identifier_reconciliation_counts" in result:
        report["identifier_reconciliation_counts"] = result["identifier_reconciliation_counts"]
    if "join_reconciliation_counts" in result:
        report["join_reconciliation_counts"] = result["join_reconciliation_counts"]
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("manifest", "packet", "p3", "output"):
        parser.add_argument("--"+key, type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--identifier-policy", choices=("exact", "postgres_unquoted_lowercase_candidate"), default="exact")
    parser.add_argument("--include-join-candidates", action="store_true")
    parser.add_argument("--collection", action="append", required=True, help="canonical_role=source_collection")
    a = parser.parse_args(argv)
    try:
        entries = [item.split("=", 1) for item in a.collection]
        roles = dict(entries)
        if len(roles) != len(entries):
            deny("SOURCE_ADAPTER_DUPLICATE_ROLE")
        report = prepare(manifest=a.manifest, version=a.version, packet_path=a.packet,
                         p3_path=a.p3, roles=roles, output=a.output, identifier_policy=a.identifier_policy, include_join_candidates=a.include_join_candidates)
        print(json.dumps({"status": "PRIVATE_MAPPING_PROPOSAL_CREATED", **report}, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, KeyError):
        print("PRIVATE_MAPPING_PROPOSAL_BLOCKED")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
