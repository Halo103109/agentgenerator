"""独立工程剥离验证（核心验收）。

把生成的 agent/（及其 tests/、spec.yaml）拷贝到 tmp_path 下的隔离目录，在 **子进程** 中：
- 以 ``python -I`` 隔离模式启动（忽略 PYTHONPATH / 用户 site / 当前目录）；
- 从 sys.path 中移除本仓库 src，并安装 import 拦截器：任何 ``agentgenerator`` 导入都会直接失败；
- 独立 import agent → build_graph(deps) → compile → 跑通完整用例（真实 HTTP 调用 uvicorn 上的模拟后台、
  人工节点 interrupt + Command(resume=...) 恢复）；
- 再用 pytest 运行生成包自带的 tests/test_generated_smoke.py。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

from conftest import TEST_CPIC_TOKEN

REPO_SRC = str((Path(__file__).resolve().parents[1] / "src"))

BLOCKER = textwrap.dedent(f"""
    import sys
    sys.path[:] = [p for p in sys.path if p and not p.startswith({REPO_SRC!r})]

    class _BlockAgentGenerator:
        def find_spec(self, name, path=None, target=None):
            if name == "agentgenerator" or name.startswith("agentgenerator."):
                raise ImportError("ejected package must not import agentgenerator: " + name)
            return None

    sys.meta_path.insert(0, _BlockAgentGenerator())
    for _m in [m for m in sys.modules if m == "agentgenerator" or m.startswith("agentgenerator.")]:
        del sys.modules[_m]
""")

DRIVER = BLOCKER + textwrap.dedent("""
    import json, os
    sys.path.insert(0, os.environ["EJECT_ROOT"])

    try:
        import agentgenerator  # noqa: F401
        raise SystemExit("agentgenerator should not be importable")
    except ImportError:
        pass

    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Command
    import agent
    from agent import AgentDeps, build_graph

    assert agent.__file__.startswith(os.environ["EJECT_ROOT"]), agent.__file__


    class Msg:
        def __init__(self, content):
            self.content = content


    class TinyLLM:
        # 外部团队自带的最小模型对象：只要有 invoke(messages)
        def invoke(self, messages):
            system = messages[0][1]
            if "理赔接待员" in system:
                return Msg(json.dumps({"intent": "precheck", "policy_no": "CPIC-2025-001",
                                       "incident_type": "illness", "visit_type": "inpatient",
                                       "incident_date": "2026-06-10", "hospital_name": "上海瑞金医院",
                                       "total_amount": 40000, "social_insurance_settled": False}))
            return Msg('{"reply": "预审完成（独立工程）"}')


    events = []
    deps = AgentDeps(llm=TinyLLM(), checkpointer=MemorySaver(),
                     secrets=AgentDeps.secrets_from_env(),
                     endpoints={"cpic_core": os.environ["CPIC_BASE_URL"]},
                     tracer=events.append)
    app = build_graph(deps).compile(checkpointer=deps.checkpointer)
    cfg = {"configurable": {"thread_id": "ejected-1"}}
    first = app.invoke({"user_input": "我在瑞金医院住院花了 4 万，没走社保"}, cfg)
    payload = first["__interrupt__"][0].value
    final = app.invoke(Command(resume={"approved": True, "payload_hash": payload["payload_hash"]}), cfg)

    leaked = [m for m in sys.modules if m == "agentgenerator" or m.startswith("agentgenerator.")]
    print(json.dumps({
        "estimated_payout": final["estimated_payout"],
        "precheck_status": final["precheck_status"],
        "human_approved": final["human_approved"],
        "reply": final["reply"],
        "interrupt_node": payload["node_id"],
        "api_calls": [[e["operation_id"], e["status_code"]] for e in events if e["event"] == "api_call"],
        "trace_blob": json.dumps(events, ensure_ascii=False),
        "leaked_modules": leaked,
    }, ensure_ascii=False))
""")


def _eject(compiled, tmp_path: Path) -> Path:
    root = tmp_path / "external_project"
    root.mkdir()
    shutil.copytree(compiled.agent_dir, root / "agent")
    shutil.copytree(compiled.output_dir / "tests", root / "tests")
    shutil.copy2(compiled.output_dir / "spec.yaml", root / "spec.yaml")
    for cache in root.rglob("__pycache__"):
        shutil.rmtree(cache)
    return root


def _env(root: Path, base_url: str) -> dict[str, str]:
    import os
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "LLM_"))}
    env.update({"EJECT_ROOT": str(root), "CPIC_BASE_URL": base_url, "CPIC_API_TOKEN": TEST_CPIC_TOKEN})
    return env


def test_ejected_agent_runs_with_zero_private_dependencies(compiled_cpic, tmp_path, live_cpic_server):
    root = _eject(compiled_cpic, tmp_path)
    proc = subprocess.run([sys.executable, "-I", "-c", DRIVER], cwd=root, env=_env(root, live_cpic_server),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["leaked_modules"] == []
    assert out["interrupt_node"] == "n_cpic_s8"
    assert out["api_calls"] == [["getPolicy", 200], ["checkHospital", 200]]  # 真实 TCP 调用，带注入的凭证
    assert out["precheck_status"] == "eligible"
    assert out["estimated_payout"] == 18000.0  # (40000 - 10000) × 60%
    assert out["human_approved"] is True and out["reply"] == "预审完成（独立工程）"
    assert TEST_CPIC_TOKEN not in out["trace_blob"]


def test_ejected_generated_smoke_tests_pass(compiled_cpic, tmp_path):
    root = _eject(compiled_cpic, tmp_path)
    runner = BLOCKER + textwrap.dedent("""
        import pytest
        raise SystemExit(pytest.main(["-q", "-p", "no:cacheprovider", "tests"]))
    """)
    proc = subprocess.run([sys.executable, "-I", "-c", runner], cwd=root, env=_env(root, "http://unused"),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert "2 passed" in proc.stdout


def test_eject_fails_loudly_if_agent_imported_private_module(compiled_cpic, tmp_path, live_cpic_server):
    """反向验证拦截器有效：往拷贝出的包里塞一个私有导入，子进程必须失败。"""
    root = _eject(compiled_cpic, tmp_path)
    init = root / "agent" / "__init__.py"
    init.write_text("import agentgenerator.llm\n" + init.read_text(encoding="utf-8"), encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", "-c", DRIVER], cwd=root, env=_env(root, live_cpic_server),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode != 0 and "must not import agentgenerator" in proc.stderr


def test_ejected_cpic_scenarios_replay_with_zero_private_dependencies(compiled_cpic, tmp_path):
    """M2 收尾：生成包 + CPIC scenarios.yaml 拷进空白目录，在 python -I + 私有导入拦截器下直接跑场景执行器。"""
    from agentgenerator.samples import CPIC_SCENARIOS_FILE

    root = _eject(compiled_cpic, tmp_path)
    shutil.copy2(CPIC_SCENARIOS_FILE, root / "tests" / "scenarios.yaml")
    runner = BLOCKER + textwrap.dedent("""
        import pytest
        code = pytest.main(["-q", "-p", "no:cacheprovider", "tests/test_scenarios.py", "tests/test_generated_smoke.py"])
        leaked = [m for m in sys.modules if m == "agentgenerator" or m.startswith("agentgenerator.")]
        print("LEAKED", leaked)
        raise SystemExit(code or (3 if leaked else 0))
    """)
    proc = subprocess.run([sys.executable, "-I", "-c", runner], cwd=root, env=_env(root, "http://unused"),
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-3000:]
    import yaml
    total = len(yaml.safe_load(CPIC_SCENARIOS_FILE.read_text(encoding="utf-8"))["scenarios"]) + 2
    assert f"{total} passed" in proc.stdout and "LEAKED []" in proc.stdout
