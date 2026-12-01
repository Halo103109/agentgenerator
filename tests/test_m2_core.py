"""M2 核心单元：SQLite 持久化、托管凭证、Typed Patch 引擎、确定性缺口引擎与字段状态兼容。"""
from __future__ import annotations

import json
import os
import stat
import threading

import pytest
from pydantic import ValidationError

from agentgenerator.builder import PrefillContext, generate_prefill
from agentgenerator.config import Settings
from agentgenerator.gaps import compute_gaps
from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec
from agentgenerator.models.ir import EdgeKind, ExecutionType
from agentgenerator.models.workbench import DevTicket, FieldMeta, GapReport, VerificationRecord, WorkbenchSession
from agentgenerator.patching import (
    PatchError,
    api_hashes,
    apply_patch,
    parse_ops,
    preview_type_change,
    prune_state_fields,
    referenced_fields,
)
from agentgenerator.persistence import (
    RevisionConflictError,
    SecretVault,
    SessionRepo,
    TicketRepo,
    VerificationRepo,
    WorkflowRepo,
    WorkspaceDB,
)

from conftest import CPIC_WORKFLOW, SAMPLE1, SAMPLE2


@pytest.fixture()
def cpic_ir():
    return import_workflow_json(CPIC_WORKFLOW)


@pytest.fixture()
def db(tmp_path):
    database = WorkspaceDB(tmp_path / "ws.db")
    yield database
    database.close()


def codes(report) -> set[str]:
    return {g.code for g in report.gaps}


# =============================================================================
# 1. 持久化
# =============================================================================
def test_schema_and_file_permissions(db, tmp_path):
    assert db.schema_version() == 1
    tables = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"workflows", "workflow_snapshots", "sessions", "tickets", "verifications"} <= tables
    assert "tainted_sources" not in tables
    assert stat.S_IMODE(os.stat(tmp_path / "ws.db").st_mode) == 0o600


def test_workflow_snapshot_persistence(db, tmp_path):
    repo = WorkflowRepo(db)
    broken = {"workflow_id": "wf1", "nodes": [{"id": "a", "properties": {"kind": "start"}}],
              "edges": [{"id": "e", "source": "a", "target": "ghost"}]}
    ir = import_workflow_json(broken)
    repo.save("wf1", ir)
    assert repo.get("wf1").source_hash == ir.source_hash
    assert repo.get_by_hash(ir.source_hash).source_hash == ir.source_hash
    fixed = import_workflow_json({**broken, "edges": []})
    repo.save("wf1", fixed)  # 同 ID 覆盖导入：当前工作流换成新版，但历史 source_hash 快照仍保留
    assert repo.get("wf1").source_hash == fixed.source_hash
    assert repo.get_by_hash(ir.source_hash).source_hash == ir.source_hash
    # 重新打开数据库（模拟重启）数据仍在
    again = WorkspaceDB(tmp_path / "ws.db")
    assert WorkflowRepo(again).get("wf1").source_hash == fixed.source_hash
    assert WorkflowRepo(again).get_by_hash(ir.source_hash).source_hash == ir.source_hash
    again.close()


def test_session_roundtrip_and_optimistic_lock(db, cpic_ir):
    repo = SessionRepo(db)
    spec = ir_to_spec(cpic_ir)
    s = WorkbenchSession(session_id="s_1", workflow_id="wf", spec=spec, baseline_spec=spec, revision=1,
                         field_meta={"bot.name": FieldMeta(provenance="upstream", confidence="high")})
    repo.create(s)
    loaded = repo.get("s_1")
    assert loaded.spec == spec and loaded.field_meta["bot.name"].confidence == "high"
    loaded.revision = 2
    repo.save(loaded, expected_revision=1)
    stale = repo.get("s_1")
    stale.revision = 3
    with pytest.raises(RevisionConflictError) as exc:
        repo.save(stale, expected_revision=1)  # 数据库已是 v2
    assert exc.value.actual == 2
    assert repo.list()[0]["revision"] == 2


def test_tickets_and_verifications(db, cpic_ir):
    spec = ir_to_spec(cpic_ir)
    SessionRepo(db).create(WorkbenchSession(session_id="s_1", workflow_id="wf", spec=spec, baseline_spec=spec))
    tickets, verifs = TicketRepo(db), VerificationRepo(db)
    t = tickets.create(DevTicket(ticket_id="t_1", session_id="s_1", gap_id="g", node_id="n", title="x",
                                 context={"a": 1}))
    t.status, t.verified = "resolved", True
    tickets.update(t)
    assert tickets.get("s_1", "t_1").verified is True and tickets.list("s_1")[0].context == {"a": 1}
    base = dict(session_id="s_1", node_id="n", capability_id="c", operation_id="o", contract_hash="c1",
                mapping_hash="m1")
    verifs.add(VerificationRecord(verification_id="v_1", status="verified", **base))
    verifs.add(VerificationRecord(verification_id="v_2", status="failed", **base))
    assert verifs.invalidate("s_1", ["n"], "changed") == 1  # 只失效有效的记录
    assert [v.status for v in verifs.list("s_1", "n")] == ["invalidated", "failed"]
    with pytest.raises(Exception):  # CHECK 约束
        db.execute("UPDATE tickets SET status = 'bogus'")


def test_db_is_thread_safe(db, cpic_ir):
    repo = WorkflowRepo(db)
    errors: list[Exception] = []

    def work(i: int) -> None:
        try:
            for j in range(10):
                repo.save(f"wf{i}_{j}", cpic_ir)
                repo.get(f"wf{i}_{j}")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and len(repo.list()) == 80


def test_secret_vault_never_lists_plaintext(tmp_path):
    vault = SecretVault(tmp_path / "secrets.json")
    desc = vault.put("CPIC_API_TOKEN", "  sk-very-secret-123456  ", ["http://127.0.0.1:8900"])
    assert desc == {"secret_ref": "CPIC_API_TOKEN", "configured": True, "source": "vault",
                    "origins": ["http://127.0.0.1:8900"], "updated_at": desc["updated_at"]}
    assert "sk-very" not in json.dumps(vault.list())
    assert vault.get_value("CPIC_API_TOKEN") == "sk-very-secret-123456"
    assert stat.S_IMODE(os.stat(tmp_path / "secrets.json").st_mode) == 0o600
    with pytest.raises(ValueError):
        vault.put("../x", "v", [])
    with pytest.raises(ValueError):
        vault.put("X", "   ", [])
    assert vault.delete("CPIC_API_TOKEN") and not vault.delete("CPIC_API_TOKEN")


# =============================================================================
# 2. Typed Patch 引擎
# =============================================================================
def test_parse_ops_is_a_discriminated_union():
    ops = parse_ops([{"op": "set_entry", "node_id": "n"},
                     {"op": "update_node_config", "node_id": "n", "api": {"timeout_s": 5}}])
    assert [type(o).__name__ for o in ops] == ["SetEntry", "UpdateNodeConfig"]
    assert ops[1].api.model_fields_set == {"timeout_s"}  # 只改显式给出的字段
    for bad in ([{"op": "rewrite_yaml", "yaml": "..."}],
                [{"op": "update_node_config", "node_id": "n", "api": {"timeout_s": 999}}],
                [{"op": "set_entry", "node_id": "n", "extra": 1}]):
        with pytest.raises(Exception):
            parse_ops(bad)


def test_patch_is_atomic_and_labelled(cpic_spec, cpic_ir):
    edge = cpic_spec.graph.out_edges("n_cpic_s2")[0]
    result = apply_patch(cpic_spec, parse_ops([
        {"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 5}, "name": "保单状态查询"},
        {"op": "update_edge", "edge_id": edge.id, "condition": 'intent == "progress_query"'},
    ]), ir=cpic_ir)
    assert result.labels == ["「查询保单」：改名为「保单状态查询」，超时 → 5 秒",
                             f"边「按诉求类型分流 → 查询理赔进度」：条件 `intent == \"progress_query\"`"]
    assert set(result.changed) == {"nodes.n_cpic_s4.name", "nodes.n_cpic_s4.api.timeout_s",
                                   f"edges.{edge.id}.condition"}
    # 第二个操作失败 → 整体失败，原 Spec 不变
    with pytest.raises(PatchError) as exc:
        apply_patch(cpic_spec, parse_ops([
            {"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 5}},
            {"op": "update_node_config", "node_id": "n_cpic_s4", "rule": {"description": "x"}}]))
    assert exc.value.index == 1 and "当前为接口节点" in str(exc.value)
    assert cpic_spec.graph.node("n_cpic_s4").api.timeout_s == 10.0


@pytest.mark.parametrize("ops,fragment", [
    ([{"op": "update_edge", "edge_id": "e_cpic_s2__cpic_s3", "condition": "__import__('os')"}], "表达式不合法"),
    ([{"op": "update_edge", "edge_id": "e_cpic_s4__cpic_s5", "condition": "x > 1"}], "只有决策边"),
    ([{"op": "update_edge", "edge_id": "e_cpic_s4__cpic_s5", "outcome": "teapot"}], "接口结果只能是"),
    ([{"op": "update_node_config", "node_id": "ghost", "name": "x"}], "节点不存在"),
    ([{"op": "update_node_config", "node_id": "n_cpic_s5", "rule": {"assignments": [{"field": "_x", "expr": "1"}]}}],
     "字段名不合法"),
    ([{"op": "update_bot_profile", "name": "../evil"}], "合法 Python 标识符"),
    ([{"op": "upsert_state_field", "state_field": {"name": "errors", "type": "list"}}], "系统字段"),
    ([{"op": "upsert_capability", "capability": {"id": "c", "base_url": "http://h/?k=sk-abcdefgh123"}}], "明文凭证"),
])
def test_patch_validation(cpic_spec, ops, fragment):
    with pytest.raises(PatchError) as exc:
        apply_patch(cpic_spec, parse_ops(ops))
    assert fragment in str(exc.value)


def test_mapping_change_changes_hash_but_timeout_does_not(cpic_spec):
    before = api_hashes(cpic_spec)
    timeout = apply_patch(cpic_spec, parse_ops([{"op": "update_node_config", "node_id": "n_cpic_s4",
                                                  "api": {"timeout_s": 3}}])).spec
    assert api_hashes(timeout) == before
    remap = apply_patch(cpic_spec, parse_ops([{"op": "update_node_config", "node_id": "n_cpic_s6",
                                                "api": {"query_params": {"name": "policy_no"}}}])).spec
    assert api_hashes(remap)["n_cpic_s6"][1] != before["n_cpic_s6"][1]
    cap = cpic_spec.capability("cpic_core").model_dump()
    cap["base_url"] = "http://127.0.0.1:9999"
    moved = apply_patch(cpic_spec, parse_ops([{"op": "upsert_capability", "capability": cap}])).spec
    assert all(api_hashes(moved)[n][0] != before[n][0] for n in before)  # 契约变了，全部接口节点受影响


def test_switch_type_preview_and_edge_conversion(cpic_spec, cpic_ir):
    preview = preview_type_change(cpic_spec, "n_cpic_s4", "rule", ir=cpic_ir).to_dict()
    assert preview["cleared"][0] == "接口绑定 cpic_core.getPolicy" and preview["outputs_before"] == ["policy"]
    assert {r["node_id"] for r in preview["downstream_readers"]} == {"n_cpic_s5", "n_cpic_s7", "n_cpic_s9"}
    assert [e["after"] for e in preview["affected_edges"]] == ["兜底边", "决策边（缺条件）", "决策边（缺条件）"]
    switched = apply_patch(cpic_spec, parse_ops([{"op": "set_node_execution_type", "node_id": "n_cpic_s4",
                                                   "execution_type": "rule"}]), ir=cpic_ir)
    node = switched.spec.graph.node("n_cpic_s4")
    assert node.execution_type is ExecutionType.rule and node.api is None and node.rule is not None
    assert {e.kind for e in switched.spec.graph.out_edges("n_cpic_s4")} == {EdgeKind.decision}
    assert switched.auto_drafted == ["nodes.n_cpic_s4.rule."]
    # 切回接口节点：按上游“接口名称”在已有能力里重新绑定，并把出边按标签还原成结果边
    back = apply_patch(switched.spec, parse_ops([{"op": "set_node_execution_type", "node_id": "n_cpic_s4",
                                                   "execution_type": "api"}]), ir=cpic_ir).spec
    assert back.graph.node("n_cpic_s4").api.operation_id == "getPolicy"
    assert {e.outcome for e in back.graph.out_edges("n_cpic_s4")} == {"success", "not_found", "error"}


def test_referenced_fields_projection(cpic_spec):
    extra = apply_patch(cpic_spec, parse_ops([{"op": "upsert_state_field",
                                                "state_field": {"name": "unused_x", "type": "str"}}])).spec
    assert "unused_x" not in referenced_fields(extra)
    assert {f.name for f in prune_state_fields(extra).state_fields} == {f.name for f in cpic_spec.state_fields}


# =============================================================================
# 3. 缺口引擎与字段状态兼容
# =============================================================================
def test_bare_cpic_draft_gaps(cpic_ir):
    report = compute_gaps(ir_to_spec(cpic_ir), ir=cpic_ir)
    assert report.blocking == 8 and {g.gap_id for g in report.gaps if g.severity == "blocking"} == {
        "api_binding_missing:n_cpic_s3", "api_binding_missing:n_cpic_s4", "api_binding_missing:n_cpic_s6",
        "decision_condition_missing:e_cpic_s2__cpic_s3", "decision_condition_missing:e_cpic_s2__cpic_s4",
        "decision_condition_missing:e_cpic_s5__cpic_s6", "human_show_fields_missing:n_cpic_s8",
        "node_not_accepted:n_cpic_s8"}
    gap = next(g for g in report.gaps if g.gap_id == "api_binding_missing:n_cpic_s4")
    assert gap.owner_role == "dev" and "getPolicy" in gap.message and gap.suggested_action
    assert {"agent_prompt_draft", "execution_type_unconfirmed"} <= codes(report)
    assert "correction" not in GapReport.model_fields
    assert not hasattr(Settings(_env_file=None), "upstream_correction_threshold")


def test_assembled_cpic_has_only_verification_warnings(cpic_spec, cpic_ir, cpic_openapi):
    report = compute_gaps(cpic_spec, ir=cpic_ir, openapi_docs={"cpic_core": cpic_openapi}, configured_secrets=set())
    assert report.blocking == 0
    assert codes(report) == {"api_not_verified", "secret_not_configured"}
    report = compute_gaps(cpic_spec, ir=cpic_ir, configured_secrets={"CPIC_API_TOKEN"})
    assert codes(report) == {"api_not_verified"}


def test_verification_states_drive_gaps(cpic_spec, cpic_ir):
    contract, mapping = api_hashes(cpic_spec)["n_cpic_s4"]
    base = dict(session_id="s", node_id="n_cpic_s4", capability_id="cpic_core", operation_id="getPolicy")
    ok = VerificationRecord(verification_id="v1", status="verified", contract_hash=contract, mapping_hash=mapping,
                            **base)
    failed = VerificationRecord(verification_id="v2", status="failed", outcome="auth_error", status_code=401,
                                contract_hash=contract, mapping_hash=mapping, note="鉴权失败", **base)
    stale = VerificationRecord(verification_id="v3", status="verified", contract_hash=contract,
                               mapping_hash="old-mapping", **base)

    def node_codes(records):
        return {g.code for g in compute_gaps(cpic_spec, ir=cpic_ir, verifications=records).gaps
                if g.node_id == "n_cpic_s4"}

    assert node_codes([]) == {"api_not_verified"}
    assert node_codes([ok]) == set()
    assert node_codes([ok, failed]) == {"api_verification_failed"}
    assert node_codes([failed, ok, stale]) == {"api_verification_stale"}  # 哈希对不上 → 视为失效


def test_required_query_param_and_tickets_are_linked(cpic_spec, cpic_ir, cpic_openapi):
    spec = apply_patch(cpic_spec, parse_ops([{"op": "update_node_config", "node_id": "n_cpic_s6",
                                               "api": {"query_params": {}}}])).spec
    ticket = DevTicket(ticket_id="t_1", session_id="s", gap_id="api_param_unmapped:n_cpic_s6", node_id="n_cpic_s6",
                       title="补参数")
    report = compute_gaps(spec, ir=cpic_ir, openapi_docs={"cpic_core": cpic_openapi}, tickets=[ticket])
    gap = next(g for g in report.gaps if g.code == "api_param_unmapped")
    assert gap.severity == "blocking" and "['name']" in gap.message
    assert gap.ticket_id == "t_1" and gap.ticket_status == "open"
    assert not any(g.code == "api_not_verified" and g.node_id == "n_cpic_s6" for g in report.gaps)


def test_review_gaps_for_upstream_noise():
    ir1 = import_workflow_json(SAMPLE1)  # 截断条款 label + 未关联本体
    report = compute_gaps(ir_to_spec(ir1), ir=ir1)
    assert {"label_truncated", "ontology_unbound"} <= codes(report)
    ir2 = import_workflow_json(SAMPLE2)  # accepted=false + 接口节点带业务条件
    report = compute_gaps(ir_to_spec(ir2), ir=ir2)
    assert {"node_not_accepted", "api_decision_edge", "api_binding_missing"} <= codes(report)
    reviewed = apply_patch(ir_to_spec(ir2), parse_ops([{"op": "update_node_config", "node_id": "n_step_2",
                                                         "reviewed": True}])).spec
    assert "node_not_accepted" not in codes(compute_gaps(reviewed, ir=ir2))


def test_field_meta_legacy_status_compatibility(db, cpic_ir, cpic_openapi, cpic_assembly):
    """老 SQLite 会话中的 5 种旧 FieldMeta.status 读取时自动映射为 unconfirmed / confirmed，且保留防覆盖保护。"""
    repo = SessionRepo(db)
    spec = ir_to_spec(cpic_ir)
    base = generate_prefill(PrefillContext(spec=spec, ir=cpic_ir, docs={"cpic_core": cpic_openapi}, history=cpic_assembly))
    filled = apply_patch(spec, [op for p in base for op in parse_ops(p.ops)], ir=cpic_ir).spec
    edited = apply_patch(filled, parse_ops([
        {"op": "update_edge", "edge_id": "e_cpic_s7__cpic_s8", "condition": "estimated_payout > 100"},
    ])).spec
    repo.create(WorkbenchSession(session_id="s_legacy", workflow_id="wf", spec=edited, baseline_spec=spec, revision=2))
    legacy_meta = {
        "nodes.n_cpic_s1.name": {"provenance": "upstream", "confidence": "high", "status": "imported", "detail": ""},
        "nodes.n_cpic_s1.agent.instruction": {"provenance": "auto_default", "confidence": "low", "status": "auto_draft", "detail": ""},
        "nodes.n_cpic_s4.api.operation_id": {"provenance": "openapi", "confidence": "high", "status": "ai_prefilled", "detail": ""},
        "edges.e_cpic_s7__cpic_s8.condition": {"provenance": "user", "confidence": "high", "status": "user_confirmed", "detail": ""},
        "nodes.n_cpic_s4.api.timeout_s": {"provenance": "chat", "confidence": "high", "status": "chat_applied", "detail": ""},
    }
    db.execute("UPDATE sessions SET field_meta = ? WHERE session_id = 's_legacy'",
               (json.dumps(legacy_meta, ensure_ascii=False),))

    loaded = repo.get("s_legacy")
    assert loaded is not None
    assert loaded.field_meta["nodes.n_cpic_s1.name"].status == "unconfirmed"
    assert loaded.field_meta["nodes.n_cpic_s1.agent.instruction"].status == "unconfirmed"
    assert loaded.field_meta["nodes.n_cpic_s4.api.operation_id"].status == "unconfirmed"
    assert loaded.field_meta["edges.e_cpic_s7__cpic_s8.condition"].status == "confirmed"
    assert loaded.field_meta["nodes.n_cpic_s4.api.timeout_s"].status == "confirmed"

    # 旧 user_confirmed 读取为 confirmed 后，重新预填依然不会静默覆盖
    proposals = generate_prefill(PrefillContext(
        spec=loaded.spec, ir=cpic_ir, docs={"cpic_core": cpic_openapi},
        history=cpic_assembly, field_meta=loaded.field_meta))
    (p,) = proposals
    assert p.slot == "edges.e_cpic_s7__cpic_s8" and p.conflict and "人工已确认" in p.reason

    with pytest.raises(ValidationError):
        FieldMeta(provenance="user", status="bogus")  # type: ignore[arg-type]
