"""Materialize a private canonical AUTHORING draft from sealed source declarations.

Not a runtime snapshot, a financial decision, or a partial approval. Every
physical option stays explicit; absent columns and source-rule dependencies
remain visible. Never access the benchmark, execute SQL, or invoke a model.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from scripts.operations.g5_financial_crosswalk_review import FinancialReviewBlocked
from scripts.operations.g5_financial_crosswalk_review_cli import private_bytes, private_json
from scripts.operations.g5_p3_original_physical_worklist import physical_index
from scripts.operations.g5_prepare_semantic_mapping_proposals import (
    proposal, table_columns, bool_value,
)
from scripts.operations.g5_targeted_financial_review_offline import (
    select_verified_seal, verify_decrypted_packet, write_private_once,
)


def deny(code):
    raise FinancialReviewBlocked(code)


def canonical_digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def verified_node_texts(workflow, inventory):
    """Check the published version, node identity/configuration and all edges."""
    if (not isinstance(workflow, Mapping) or workflow.get("active") is not True
        or not workflow.get("versionId")
        or workflow["versionId"] != workflow.get("activeVersionId")
        or not isinstance(inventory, Mapping)
        or inventory.get("identities_configs_bodies_and_edges_matched_baseline") is not True):
        deny("AUTHORING_PUBLISHED_SOURCE_NOT_VERIFIED")
    nodes = workflow.get("nodes")
    refs = inventory.get("nodes")
    if not isinstance(nodes, list) or not isinstance(refs, list) or not nodes or len(nodes) != len(refs):
        deny("AUTHORING_NODE_INVENTORY_DRIFT")
    names = {}
    texts = []
    for i, (node, ref) in enumerate(zip(nodes, refs), 1):
        if (not isinstance(node, Mapping) or not isinstance(ref, Mapping)
            or ref.get("ordinal") != i or not isinstance(node.get("id"), str)
            or not isinstance(node.get("name"), str) or node["name"] in names
            or hashlib.sha256(node["id"].encode()).hexdigest() != ref.get("node_id_sha256")
            or canonical_digest(node.get("parameters")) != ref.get("parameter_sha256")
            or node.get("type", "").split(".")[-1] != ref.get("node_type")):
            deny("AUTHORING_NODE_IDENTITY_OR_BODY_DRIFT")
        names[node["name"]] = i
        p = node["parameters"]
        code, query = p.get("jsCode", ""), p.get("query", "")
        if not isinstance(code, str) or not isinstance(query, str):
            deny("AUTHORING_NODE_TEXT_INVALID")
        texts.append((i, ref.get("source_reachability"), code + "\n" + query))
    edges = set()
    for name, channels in workflow.get("connections", {}).items():
        if name not in names or set(channels) != {"main"}:
            deny("AUTHORING_EDGE_DRIFT")
        for index, branch in enumerate(channels["main"]):
            for edge in branch:
                if edge["node"] not in names or edge.get("type") != "main":
                    deny("AUTHORING_EDGE_DRIFT")
                edges.add((names[name], names[edge["node"]], "main", index, edge["index"]))
    expected = {(e["from"], e["to"], e["connection_type"], e["source_port"], e["target_port"])
                for e in inventory["edges"]}
    if edges != expected or len(edges) != len(inventory["edges"]):
        deny("AUTHORING_EDGE_DRIFT")
    return texts


def token_hit(text, token):
    return isinstance(text, str) and bool(re.search(
        r"(?<![A-Za-z_0-9])" + re.escape(token) + r"(?![A-Za-z_0-9])", text, re.I
    ))


def materialize(packet, p3_bytes, stored_proposal, workflow, inventory, packet_sha):
    roles = stored_proposal.get("source_roles")
    expected = proposal(packet, p3_bytes, roles,
                        identifier_policy="postgres_unquoted_lowercase_candidate",
                        include_join_candidates=True)
    expected["packet_plaintext_sha256"] = packet_sha
    if expected != stored_proposal:
        deny("AUTHORING_PROPOSAL_DRIFT")
    texts = verified_node_texts(workflow, inventory)
    physical, _ = physical_index(p3_bytes, packet["origin"]["p3_snapshot_sha256"])
    originals = {(collection, row["source_row_sha256"]): row["source_fields_unreviewed"]
                 for collection, rows in packet["collections"].items() for row in rows}
    source_rules = [
        (ref, fields) for (collection, ref), fields in originals.items()
        if collection == roles["rules"]
    ]
    rows, scopes, blockers = [], [], []
    totals = Counter()
    for record in expected["records"]:
        key = (record["source_collection"], record["source_row_sha256"])
        original = originals[key]
        role = record["candidate_destination_collection"]
        fields = record["proposed_declarations_unapproved"]
        active = record["source_active"]
        rec = {
            "source_collection": key[0], "source_row_sha256": key[1],
            "canonical_collection": role, "source_active": active,
            "classification": "UNRESOLVED", "selected_option": None,
            "canonical_index": None, "accounting_approved": False,
            "canonical_field_options": [],
            "required_semantic_review_fields": record["fields_requiring_material_review"],
        }
        # Copy source semantics only as quarantined human review material.
        # SQL filter hints, instructions and join expressions are never inserted
        # into canonical fields, even if the draft is opened by an operator.
        rec["source_definition_for_human_review_only"] = {
            k: original[k] for k in record["fields_requiring_material_review"] if k in original
        }
        if role == "table_catalog":
            group = table_columns(fields)
            choices = record["identifier_reconciliation_unapproved"]["options"]
            for option in choices:
                if not option["full_shape_candidate"]:
                    missing = []
                    for col in option["missing_declared_columns"]:
                        dependencies = [
                            {"rule_source_sha256": ref, "source_active": bool_value(rule["is_active"])}
                            for ref, rule in source_rules if token_hit(rule.get("rule_content"), col)
                        ]
                        missing.append({
                            "legacy_column": col,
                            "column_missing_across_inventory": col in option["missing_across_inventory"],
                            "rule_mentions_not_equivalence_proof": dependencies,
                            "reachable_node_mentions": [
                                ordinal for ordinal, reach, text in texts
                                if reach == "REACHABLE_FROM_WEBHOOK" and token_hit(text, col)
                            ],
                            "resolution": "REQUIRES_SOURCE_EVIDENCE",
                        })
                    blockers.append({"source_row_sha256": key[1],
                                     "qualified_table_option": option["qualified_table"],
                                     "missing_columns": missing,
                                     "ambiguous_columns": option["ambiguous_declared_columns"],
                                     "incompatible_columns": option["incompatible_type_family_columns"],
                                     "colliding_columns": option["colliding_physical_columns"]})
                    continue
                schema, table = option["qualified_table"].split(".")
                binding = {name: values[0] for name, values in option["column_candidates_unapproved"].items()}
                row = {k: v for k, v in fields.items() if k not in group and k != "grain"}
                row.update(schema_name=schema, table_name=table)
                row.update({k: [binding[c] for c in v] for k, v in group.items()})
                row["columns"] = [{"name": col, "data_type": physical[(schema, table)][col]}
                                  for col in sorted(set(binding.values()))]
                # No nullability, grain identifier, key uniqueness, cardinality
                # or executable join is inferred from column names/types.
                rec["canonical_field_options"].append(row)
            rec["declared_grain_for_review_only"] = fields["grain"]
            rec["join_candidates_for_review_only"] = record.get("join_reconciliation_unapproved", {})
            if fields["metric_columns"] and active and len(rec["canonical_field_options"]) == 1:
                terms = [fields["table_name"], *fields["metric_columns"]]
                rules = [
                    {"source_row_sha256": ref, "declared_intents": json.loads(rule["applies_to_intents"])
                     if isinstance(rule["applies_to_intents"], str) else rule["applies_to_intents"]}
                    for ref, rule in source_rules
                    if bool_value(rule["is_active"]) and any(token_hit(rule.get("rule_content"), t) for t in terms)
                ]
                scopes.append({"table_source_sha256": key[1],
                               "source_rule_mentions": rules,
                               "required_definition_reviews": ["metric_meaning", "aggregation", "grain",
                                                               "sign", "filters", "period", "intent"],
                               "first_capability_proven": False})
        elif role == "entities":
            for binding in record.get("identifier_reconciliation_unapproved", {}).get("candidate_bindings", []):
                rec["canonical_field_options"].append({
                    **fields, "target_table": binding["qualified_table"],
                    "target_column": binding["target_column"],
                })
        else:
            rec["canonical_field_options"].append(dict(fields))
        totals["source_rows"] += 1
        totals["active_source_rows" if active else "inactive_source_rows"] += 1
        totals["rows_with_canonical_field_options"] += bool(rec["canonical_field_options"])
        totals["rows_with_one_option"] += len(rec["canonical_field_options"]) == 1
        totals["rows_without_options"] += not rec["canonical_field_options"]
        totals["canonical_" + role] += len(rec["canonical_field_options"])
        rows.append(rec)
    return {
        "contract": "private-canonical-authoring-draft-not-runtime-v1",
        "status": "UNAPPROVED_AUTHORING_ONLY",
        "source_version_sha256": packet["origin"]["source_version_sha256"],
        "packet_plaintext_sha256": packet_sha,
        "p3_snapshot_sha256": packet["origin"]["p3_snapshot_sha256"],
        "verified_published_inventory_sha256": canonical_digest(inventory),
        "verified_published_nodes": len(texts),
        "source_proposal_sha256": canonical_digest(stored_proposal),
        "candidate_authoring_rows": rows, "physical_option_blockers": blockers,
        "metric_scope_options_unapproved": scopes,
        "counts": dict(sorted(totals.items())),
        "tenant_id": None, "semantic_agent_version": None,
        "canonical_context_fingerprint": None, "query_patterns_included": False,
        "benchmark_used": False, "accounting_approved": False,
        "generator_context_eligible": False, "context_activated": False,
        "financial_sql_executed": False,
    }


def prepare_private(*, manifest, version, packet_path, p3_path, proposal_path,
                    workflow, inventory, output):
    root = packet_path.parent
    if (os.name != "posix" or output.parent != root or root.is_symlink()
        or root.stat().st_uid != os.geteuid() or stat.S_IMODE(root.stat().st_mode) != 0o700):
        deny("AUTHORING_PRIVATE_LOCATION_INVALID")
    seal = select_verified_seal(private_json(manifest), version)
    packet, report = verify_decrypted_packet(private_bytes(packet_path), seal)
    result = materialize(packet, private_bytes(p3_path, 3_000_000),
                         private_json(proposal_path), workflow, inventory,
                         report["packet_plaintext_sha256"])
    raw = (json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(raw) > 8_000_000:
        deny("AUTHORING_PRIVATE_SIZE_INVALID")
    write_private_once(output, raw)
    return {"status": result["status"], "counts": result["counts"],
            "metric_scope_options": len(result["metric_scope_options_unapproved"]),
            "verified_published_nodes": result["verified_published_nodes"],
            "private_draft_sha256": hashlib.sha256(raw).hexdigest(),
            "accounting_approved": False, "context_activated": False, "sql_executed": False}
