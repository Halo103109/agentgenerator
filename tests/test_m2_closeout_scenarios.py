"""M2 收尾 ②：scenarios.yaml v1 + 生成包固定执行器 tests/test_scenarios.py + CPIC 行为快照；
场景独立于 SPEC_HASH、重编译保留、运行工件指纹排除 tests/。"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentgenerator.compiler import compile_spec
from agentgenerator.compiler.codegen import MANIFEST_NAME, SCENARIO_RUNNER, SCENARIOS_FILE
from agentgenerator.compiler.import_guard import check_source
from agentgenerator.runtime import HostedRuntime
from agentgenerator.runtime.host import package_fingerprint
from agentgenerator.samples import CPIC_SCENARIOS_FILE

from conftest import TEST_CPIC_TOKEN, make_mock_llm

BOT = "cpic_claim_assistant"
REQUIRED_IDS = {"valid_approved", "valid_rejected", "valid_tampered_hash", "waiting_period", "policy_inactive",
                "policy_not_found", "hospital_not_compliant", "below_deductible", "accident_in_wait", "progress_query",
                "progress_404", "auth_error_401", "upstream_503", "other_intent", "bad_enum", "llm_hijack",
                "rule_halt_eval_error", "rule_halt_missing_input", "waiting_period_business_clock"}


def _scenarios() -> dict:
    return yaml.safe_load(CPIC_SCENARIOS_FILE.read_text(encoding="utf-8"))


def _run_pytest(bot_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=bot_dir,
                          capture_output=True, text=True, timeout=180)


def _write_scenarios(bot_dir: Path, doc: dict) -> None:
    (bot_dir / SCENARIOS_FILE).write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")


# =============================================================================
# 格式与快照内容
# =============================================================================
def test_cpic_snapshot_format_and_coverage():
    doc = _scenarios()
    assert doc["schema_version"] == 1 and doc["bot"] == BOT and doc["business_now"] == "2026-11-30"
    ids = [s["id"] for s in doc["scenarios"]]
    assert len(ids) == len(set(ids)) and REQUIRED_IDS <= set(ids)
    allowed = {"id", "description", "user_input", "inputs", "llm_responses", "http_mocks", "resume", "expect",
               "business_now", "business_tz"}
    expect_keys = {"status", "error_type", "state", "interrupt_node", "visited_nodes", "forbidden_nodes", "api_calls",
                   "forbidden_api_calls", "reply_contains"}
    for s in doc["scenarios"]:
        assert set(s) <= allowed and set(s["expect"]) <= expect_keys, s["id"]
    by_id = {s["id"]: s for s in doc["scenarios"]}
    assert by_id["valid_tampered_hash"]["resume"]["payload_hash"] == "tampered-0000"
    assert by_id["valid_tampered_hash"]["expect"]["state"]["human_approved"] is False
    halt = by_id["rule_halt_eval_error"]["expect"]
    assert halt["status"] == "error" and halt["error_type"] == "RuleEvaluationError"
    assert {"n_cpic_s6", "n_cpic_s8", "n_cpic_s9"} <= set(halt["forbidden_nodes"])  # 不滑入任何下游 / 兜底答复
    # 快照是脱敏数据：没有凭证、没有完整证件号
    text = CPIC_SCENARIOS_FILE.read_text(encoding="utf-8")
    assert TEST_CPIC_TOKEN not in text and "sk-" not in text and "Bearer" not in text


def test_runner_template_is_compact_and_whitelisted():
    code_lines = [ln for ln in SCENARIO_RUNNER.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert 50 <= len(code_lines) <= 75, len(code_lines)
    roots = set()
    import ast
    for node in ast.walk(ast.parse(SCENARIO_RUNNER)):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            roots.add((node.module or "").split(".")[0])
    assert roots - set(sys.stdlib_module_names) == {"httpx", "pytest", "yaml", "langgraph", "agent"}
    # 测试执行器允许 dev 依赖（pytest / pyyaml），但同样不得有私有导入与动态导入 / 执行
    assert [v for v in check_source(SCENARIO_RUNNER, "t.py") if "非白名单依赖" not in v.reason] == []


# =============================================================================
# 在生成包里直接回放快照
# =============================================================================
def test_cpic_snapshot_replays_green_in_generated_package(compiled_cpic):
    shutil.copy2(CPIC_SCENARIOS_FILE, compiled_cpic.output_dir / SCENARIOS_FILE)
    proc = _run_pytest(compiled_cpic.output_dir, "tests/test_scenarios.py")
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]
    assert f"{len(_scenarios()['scenarios'])} passed" in proc.stdout


def test_runner_skips_gracefully_without_scenarios(compiled_cpic):
    proc = _run_pytest(compiled_cpic.output_dir, "tests")
    assert proc.returncode == 0, proc.stdout[-3000:]
    assert "2 passed, 1 skipped" in proc.stdout
    _write_scenarios(compiled_cpic.output_dir, {"schema_version": 1, "scenarios": []})
    assert _run_pytest(compiled_cpic.output_dir, "tests/test_scenarios.py").returncode == 0


@pytest.mark.parametrize("mutate,needle", [
    (lambda s: s["expect"]["state"].update(precheck_status="eligible"), "precheck_status"),
    (lambda s: s["expect"].update(api_calls=["getPolicy", "checkHospital"]), "assert"),
    (lambda s: s["expect"].update(forbidden_nodes=["n_cpic_s4"]), "assert"),
    (lambda s: s.update(http_mocks=[]), "未声明 http_mocks"),
    (lambda s: s.update(llm_responses=[]), "llm_responses 不足"),
])
def test_runner_catches_behavior_drift(compiled_cpic, mutate, needle):
    doc = _scenarios()
    case = copy.deepcopy(next(s for s in doc["scenarios"] if s["id"] == "waiting_period"))
    mutate(case)
    _write_scenarios(compiled_cpic.output_dir, {**doc, "scenarios": [case]})
    proc = _run_pytest(compiled_cpic.output_dir, "tests/test_scenarios.py")
    assert proc.returncode == 1 and "1 failed" in proc.stdout and needle in proc.stdout, proc.stdout[-3000:]


def test_runner_rejects_wrong_error_expectation(compiled_cpic):
    doc = _scenarios()
    case = copy.deepcopy(next(s for s in doc["scenarios"] if s["id"] == "rule_halt_missing_input"))
    case["expect"] = {"status": "completed"}  # 期望“正常完成”的快照必须被 halt 打破
    _write_scenarios(compiled_cpic.output_dir, {**doc, "scenarios": [case]})
    proc = _run_pytest(compiled_cpic.output_dir, "tests/test_scenarios.py")
    assert proc.returncode == 1 and "RuleEvaluationError" in proc.stdout


# =============================================================================
# 独立哈希、重编译保留与运行指纹隔离
# =============================================================================
def test_scenarios_file_is_unmanaged_and_survives_recompile(tmp_path, cpic_spec):
    first = compile_spec(cpic_spec, tmp_path)
    manifest = json.loads((first.output_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert "tests/test_scenarios.py" in manifest["files"] and SCENARIOS_FILE not in manifest["files"]
    shutil.copy2(CPIC_SCENARIOS_FILE, first.output_dir / SCENARIOS_FILE)
    second = compile_spec(cpic_spec, tmp_path)  # 不 force：scenarios.yaml 不会触发 ManagedFilesModifiedError
    assert second.spec_hash == first.spec_hash  # 场景不混入 SPEC_HASH
    assert (second.output_dir / SCENARIOS_FILE).read_bytes() == CPIC_SCENARIOS_FILE.read_bytes()
    assert SCENARIOS_FILE not in second.written and SCENARIOS_FILE not in second.removed_stale
    changed = cpic_spec.model_copy(update={"revision": cpic_spec.revision + 1})
    third = compile_spec(changed, tmp_path)
    assert (third.output_dir / SCENARIOS_FILE).exists()
    init = (third.output_dir / "agent" / "__init__.py").read_text(encoding="utf-8")
    assert f"SPEC_HASH = {first.spec_hash!r}" in init


def test_runtime_fingerprint_excludes_tests_dir(compiled_cpic):
    bot = compiled_cpic.output_dir
    before = package_fingerprint(bot)
    shutil.copy2(CPIC_SCENARIOS_FILE, bot / SCENARIOS_FILE)
    manifest_path = bot / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["tests/test_scenarios.py"] = "0" * 64        # 测试模板升级 / 改测例
    manifest["files"]["tests/test_new_case.py"] = "1" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert package_fingerprint(bot) == before
    manifest["files"]["agent/graph.py"] = "2" * 64                 # 运行工件变化仍然会改变指纹
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert package_fingerprint(bot) != before


def test_editing_scenarios_does_not_break_pending_session(tmp_path, cpic_spec, mock_cpic_client):
    compile_spec(cpic_spec, tmp_path)
    rt = HostedRuntime(tmp_path, llm=make_mock_llm(), http_client=mock_cpic_client,
                       secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN}, endpoints={"cpic_core": "http://cpic-mock"})
    first = rt.run(BOT, "VALID", thread_id="pending")
    assert first.status == "interrupted"
    shutil.copy2(CPIC_SCENARIOS_FILE, tmp_path / BOT / SCENARIOS_FILE)
    compile_spec(cpic_spec, tmp_path)  # 同一 Spec 重编译（携带场景文件）
    (tmp_path / BOT / SCENARIOS_FILE).write_text("schema_version: 1\nscenarios: []\n", encoding="utf-8")
    final = rt.resume(BOT, "pending", {"approved": True, "payload_hash": first.interrupts[0]["payload_hash"]})
    assert final.status == "completed" and final.state["human_approved"] is True
