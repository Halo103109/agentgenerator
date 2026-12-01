"""工作台视图拼装：会话视图、补丁 dry-run 预览与 Spec Diff。"""
from __future__ import annotations

import difflib
from typing import Any, Mapping

from agentgenerator.builder import PROVENANCE_LABELS
from agentgenerator.gaps import verification_state
from agentgenerator.models.ir import WorkflowIR
from agentgenerator.models.workbench import DevTicket, GapReport, VerificationRecord, WorkbenchSession
from agentgenerator.openapi_client import OpenAPIDoc
from agentgenerator.patching import (
    PatchResult,
    SetNodeExecutionType,
    api_hashes,
    ir_node_for,
    node_io,
    preview_type_change,
    prune_state_fields,
    upstream_operation_id,
)
from agentgenerator.samples import SAMPLES
from agentgenerator.spec_store import SpecStore, diff_specs

from .errors import ServiceError

__all__ = ["build_session_view", "build_dry_run_view", "build_diff_view"]


def build_session_view(
    session: WorkbenchSession,
    *,
    ir: WorkflowIR | None,
    report: GapReport,
    verifications: list[VerificationRecord],
    tickets: list[DevTicket],
    docs: Mapping[str, OpenAPIDoc],
    secrets: list[dict[str, Any]],
) -> dict[str, Any]:
    vstate = verification_state(session.spec, verifications)
    spec = session.spec

    node_gaps: dict[str, dict[str, int]] = {}
    edge_gaps: dict[str, dict[str, int]] = {}
    for g in report.gaps:
        target = edge_gaps.setdefault(g.edge_id, {"blocking": 0, "warning": 0}) if g.edge_id else (
            node_gaps.setdefault(g.node_id, {"blocking": 0, "warning": 0}) if g.node_id else None)
        if target is not None:
            target[g.severity] += 1

    canvas_nodes = []
    upstream: dict[str, Any] = {}
    for n in spec.graph.nodes:
        reads, writes = node_io(n)
        v = vstate.get(n.id)
        pos = session.layout_overrides.get(n.id)
        canvas_nodes.append({
            "id": n.id, "name": n.name, "execution_type": n.execution_type.value,
            "x": pos["x"] if pos and "x" in pos else n.source.x,
            "y": pos["y"] if pos and "y" in pos else n.source.y,
            "color": n.source.color, "step_key": n.source.step_key,
            "business_type": n.source.business_type, "class_id": n.source.class_id,
            "class_label": n.source.class_label, "kind": n.source.kind, "role": n.source.role,
            "needs_review": n.needs_review, "is_entry": n.id == spec.graph.entry,
            "gaps": node_gaps.get(n.id, {"blocking": 0, "warning": 0}),
            "verification": v["status"] if v else None, "reads": reads, "writes": writes,
        })
        ir_node = ir_node_for(ir, n)
        if ir_node is not None:
            upstream[n.id] = {
                "node_uuid": ir_node.id, "raw_label": ir_node.raw_label, "ins_name": ir_node.ins_name,
                "label_truncated": ir_node.label_truncated, "business_type": ir_node.business_type,
                "structural_role": ir_node.structural_role.model_dump(),
                "ontology": ir_node.ontology.model_dump(mode="json"), "accepted": ir_node.accepted,
                "suggestion": ir_node.execution.model_dump(mode="json"), "review_reasons": ir_node.review_reasons,
                "properties": ir_node.custom_properties(), "operation_hint": upstream_operation_id(ir_node),
            }

    canvas_edges = [{
        "id": e.id, "source": e.source, "target": e.target, "kind": e.kind.value, "label": e.label,
        "condition": e.condition, "is_default": e.is_default, "outcome": e.outcome,
        "gaps": edge_gaps.get(e.id, {"blocking": 0, "warning": 0}),
    } for e in spec.graph.edges]

    capabilities = []
    for cap_id, doc in docs.items():
        src = session.openapi.get(cap_id)
        if src is None and spec.capability(cap_id) is None:
            continue
        capabilities.append({
            "capability_id": cap_id, "title": doc.title, "url": src.url if src else None,
            "loaded_at": src.loaded_at if src else None,
            "operations": [{"operation_id": o.operation_id, "method": o.method, "path": o.path,
                            "summary": o.summary,
                            "parameters": [{"name": p.name, "in": p.location, "required": p.required,
                                            "type": p.schema_type, "description": p.description}
                                           for p in o.parameters if p.location in ("path", "query")],
                            "responses": {k: v.get("description", "") for k, v in o.responses.items()}}
                           for o in doc.operations.values()]})

    sample = SAMPLES.get(session.sample or "")
    return {
        "session": {"session_id": session.session_id, "workflow_id": session.workflow_id, "title": session.title,
                    "sample": session.sample, "revision": session.revision, "created_at": session.created_at,
                    "updated_at": session.updated_at, "openapi_url": session.openapi_url,
                    "compiled": session.compiled.model_dump() if session.compiled else None,
                    "has_history": session.history_assembly is not None,
                    "has_custom_layout": bool(session.layout_overrides)},
        "spec": spec.to_dict(),
        "canvas": {"nodes": canvas_nodes, "edges": canvas_edges, "entry": spec.graph.entry},
        "upstream": upstream,
        "workflow": {"name": ir.name if ir else None, "description": ir.description if ir else None,
                     "source_hash": ir.source_hash if ir else None,
                     "diagnostics": [d.model_dump() for d in ir.diagnostics] if ir else []},
        "gaps": [g.model_dump() for g in report.gaps],
        "gap_summary": {"total": len(report.gaps), "blocking": report.blocking, "warning": report.warning,
                        "business": report.business, "dev": report.dev},
        "field_meta": {k: v.model_dump() for k, v in session.field_meta.items()},
        "verifications": {nid: {"status": s["status"], "current": s["current"],
                                "record": s["record"].model_dump() if s["record"] else None}
                          for nid, s in vstate.items()},
        "tickets": [t.model_dump() for t in tickets],
        "messages": [m.model_dump() for m in session.messages[-200:]],
        "prefill": [p.model_dump() for p in session.prefill],
        "secrets": secrets,
        "capabilities": capabilities,
        "test_hints": dict(sample.test_params) if sample else {},
        "sample_info": sample.to_dict() if sample else None,
        "provenance_labels": PROVENANCE_LABELS,
    }


def build_dry_run_view(
    session: WorkbenchSession,
    result: PatchResult,
    ops: list[Any],
    *,
    ir: WorkflowIR | None,
    report: GapReport,
) -> dict[str, Any]:
    before, after = api_hashes(session.spec), api_hashes(result.spec)
    previews = [preview_type_change(session.spec, op.node_id, op.execution_type, ir=ir).to_dict()
                for op in ops if isinstance(op, SetNodeExecutionType)]
    old_text = session.spec.to_yaml().splitlines(keepends=True)
    new_text = result.spec.to_yaml().splitlines(keepends=True)
    return {
        "dry_run": True, "base_revision": session.revision, "labels": result.labels, "changed": result.changed,
        "diff": "".join(difflib.unified_diff(old_text, new_text, f"v{session.revision}", "预览")),
        "previews": previews,
        "invalidates": sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n)),
        "gaps_after": {"blocking": report.blocking, "warning": report.warning,
                       "gaps": [g.model_dump() for g in report.gaps]},
    }


def build_diff_view(session: WorkbenchSession, *, against: str, store: SpecStore) -> dict[str, Any]:
    current = session.spec.model_copy(update={"revision": session.revision})
    if against == "compiled":
        if session.compiled is None:
            raise ServiceError(404, "该会话还没有编译过")
        try:
            base = store.load(session.compiled.bot_name, session.compiled.spec_revision)
        except FileNotFoundError as exc:
            raise ServiceError(404, str(exc)) from None
        current = prune_state_fields(current)
    elif against == "baseline":
        base = session.baseline_spec.model_copy(update={"revision": 1})
    else:
        raise ServiceError(422, "against 只能是 baseline 或 compiled")
    d = diff_specs(base, current)
    return {"against": against, **d.__dict__, "spec_yaml": session.spec.to_yaml()}
