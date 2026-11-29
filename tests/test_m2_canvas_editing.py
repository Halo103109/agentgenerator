"""M2 工作台画布拖拽布局持久化与结构编辑（add_node / delete_node / add_edge / delete_edge / update_edge 重连）测试。"""
from __future__ import annotations

import pytest

from agentgenerator.patching import PatchError, apply_patch, parse_ops
from conftest import TEST_CPIC_TOKEN, new_cpic_session


def test_layout_save_and_reset_do_not_bump_revision_or_invalidate_verifications(make_workbench):
    c = make_workbench()
    view = new_cpic_session(c)
    sid, rev = view["session"]["session_id"], view["session"]["revision"]
    assert view["session"]["has_custom_layout"] is False

    # 先对保单查询节点做一次真实试调，确保为 verified
    assert c.put("/api/secrets/CPIC_API_TOKEN", json={"value": TEST_CPIC_TOKEN, "session_id": sid}).status_code == 200
    assert c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call",
                  json={"params": {"policy_no": "CPIC-2025-001"}}).status_code == 200
    corr_before = c.get(f"/api/sessions/{sid}").json()["correction"]["rate"]

    # 拖拽移动多个节点坐标
    r = c.patch(f"/api/sessions/{sid}/layout", json={
        "positions": {"n_cpic_s1": {"x": 120.5, "y": -80.25}, "n_cpic_s4": {"x": 360, "y": 40}},
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["has_custom_layout"] is True
    sess = body["session"]
    # 布局调整绝不递增 Spec revision、不污染上游纠错率、不令试调失效
    assert sess["session"]["revision"] == rev
    assert sess["correction"]["rate"] == corr_before
    assert sess["verifications"]["n_cpic_s4"]["status"] == "verified"
    n1 = next(n for n in sess["canvas"]["nodes"] if n["id"] == "n_cpic_s1")
    assert (n1["x"], n1["y"]) == (120.5, -80.25)

    # 重启（同数据库）后拖拽布局仍在
    c2 = make_workbench()
    reloaded = c2.get(f"/api/sessions/{sid}").json()
    assert reloaded["session"]["has_custom_layout"] is True
    n1_re = next(n for n in reloaded["canvas"]["nodes"] if n["id"] == "n_cpic_s1")
    assert (n1_re["x"], n1_re["y"]) == (120.5, -80.25)

    # 一键还原上游排版
    reset = c2.patch(f"/api/sessions/{sid}/layout", json={"reset": True}).json()
    assert reset["has_custom_layout"] is False
    n1_orig = next(n for n in reset["session"]["canvas"]["nodes"] if n["id"] == "n_cpic_s1")
    assert (n1_orig["x"], n1_orig["y"]) == (-520, 0)


def test_add_delete_reconnect_nodes_and_edges_via_typed_patch(workbench):
    c = workbench
    view = new_cpic_session(c)
    sid, rev = view["session"]["session_id"], view["session"]["revision"]

    # 1) 新增携带本体类型的规则节点 + 新增连线
    r = c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [
            {
                "op": "add_node",
                "node_id": "n_extra_check",
                "name": "复核医院等级",
                "execution_type": "rule",
                "x": 240,
                "y": 180,
                "class_id": "a7d3e9f1-2b4c-4d6e-8f0a-1c3e5a7b9d21",
                "class_label": "业务规则",
                "color": "#FFF9C4",
            },
            {"op": "add_edge", "edge_id": "e_extra_1", "source": "n_cpic_s7", "target": "n_extra_check"},
        ],
    })
    assert r.status_code == 200, r.text
    rev = r.json()["revision"]
    sess = r.json()["session"]
    added = next(n for n in sess["canvas"]["nodes"] if n["id"] == "n_extra_check")
    assert added["class_label"] == "业务规则" and added["x"] == 240 and added["needs_review"] is True
    e_new = next(e for e in sess["canvas"]["edges"] if e["id"] == "e_extra_1")
    assert (e_new["source"], e_new["target"], e_new["kind"]) == ("n_cpic_s7", "n_extra_check", "decision")

    # 2) 重连边端点（update_edge 支持修改 target/source），禁止自环
    bad_loop = c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_edge", "edge_id": "e_extra_1", "target": "n_cpic_s7"}],
    })
    assert bad_loop.status_code == 422

    reconn = c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_edge", "edge_id": "e_extra_1", "source": "n_cpic_s5", "target": "n_extra_check"}],
    })
    assert reconn.status_code == 200, reconn.text
    rev = reconn.json()["revision"]
    assert next(e for e in reconn.json()["session"]["canvas"]["edges"] if e["id"] == "e_extra_1")["source"] == "n_cpic_s5"

    # 3) 先给新增节点保存拖拽坐标，再删除该节点：应级联删除关联连线并清理 layout_overrides
    c.patch(f"/api/sessions/{sid}/layout", json={"positions": {"n_extra_check": {"x": 500, "y": 200}}})
    deleted = c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "delete_node", "node_id": "n_extra_check"}],
    })
    assert deleted.status_code == 200, deleted.text
    rev = deleted.json()["revision"]
    sess2 = deleted.json()["session"]
    assert all(n["id"] != "n_extra_check" for n in sess2["canvas"]["nodes"])
    assert all(e["id"] != "e_extra_1" for e in sess2["canvas"]["edges"])
    assert sess2["session"]["has_custom_layout"] is False

    # 4) 删除当前入口节点时必须提供有效 new_entry
    no_entry = c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "delete_node", "node_id": "n_cpic_s1"}],
    })
    assert no_entry.status_code == 422 and "new_entry" in no_entry.json()["detail"]["message"]

    ok_entry = c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "delete_node", "node_id": "n_cpic_s1", "new_entry": "n_cpic_s2"}],
    })
    assert ok_entry.status_code == 200
    assert ok_entry.json()["session"]["canvas"]["entry"] == "n_cpic_s2"


def test_add_edge_promotes_existing_sequence_sibling_and_blocks_deleting_last_node(cpic_spec):
    # 删除除最后 1 个节点外的全部节点后，不允许再删最后一个节点
    nodes = [n.id for n in cpic_spec.graph.nodes]
    ops = [{"op": "delete_node", "node_id": nid} for nid in nodes[1:]]
    one_left = apply_patch(cpic_spec, parse_ops(ops)).spec
    with pytest.raises(PatchError, match="最后一个节点"):
        apply_patch(one_left, parse_ops([{"op": "delete_node", "node_id": nodes[0]}]))

    # 在仅有 1 条顺序边的节点上新增第二条出边时，原顺序边自动升格为兜底决策边
    two = apply_patch(one_left, parse_ops([
        {"op": "add_node", "node_id": "n_b", "name": "B", "execution_type": "rule"},
        {"op": "add_node", "node_id": "n_c", "name": "C", "execution_type": "rule"},
        {"op": "add_edge", "edge_id": "e_1", "source": nodes[0], "target": "n_b"},
    ])).spec
    assert two.graph.out_edges(nodes[0])[0].kind.value == "sequence"
    branched = apply_patch(two, parse_ops([
        {"op": "add_edge", "edge_id": "e_2", "source": nodes[0], "target": "n_c", "condition": "bool(user_input)"},
    ])).spec
    outs = {e.id: e for e in branched.graph.out_edges(nodes[0])}
    assert outs["e_1"].kind.value == "decision" and outs["e_1"].is_default is True
    assert outs["e_2"].kind.value == "decision" and outs["e_2"].condition == "bool(user_input)"
