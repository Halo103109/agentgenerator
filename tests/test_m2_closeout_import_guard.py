"""M2 收尾 ③：生成包 import 白名单门禁（compiler/import_guard.py + scripts/check_generated_imports.py）。"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agentgenerator.compiler.import_guard import (
    CORE_THIRD_PARTY,
    allowed_roots,
    check_package,
    check_source,
    format_violations,
)

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check_generated_imports.py"


def test_compiled_cpic_package_passes(compiled_cpic):
    assert check_package(compiled_cpic.output_dir) == []
    assert check_package(compiled_cpic.agent_dir) == []   # 直接给 agent/ 目录也可以


@pytest.mark.parametrize("code", [
    "import os\nimport json\nfrom datetime import date\nfrom typing import Any\n",
    "from __future__ import annotations\nimport zoneinfo\n",
    "from . import deps\nfrom ..runtime_lib.expr import evaluate\n",
    "import agent.deps\nfrom agent import build_graph\n",
    "import langgraph.graph\nfrom langchain_core.messages import AIMessage\nimport httpx\nfrom pydantic import BaseModel\n",
    "import re\nPATTERN = re.compile('x')\n",                 # re.compile 是属性调用，不是内建 compile
    "def build(graph):\n    return graph.compile(checkpointer=None)\n",
])
def test_whitelisted_sources_pass(code):
    assert check_source(code, "agent/x.py") == []


@pytest.mark.parametrize("code,reason", [
    ("import agentgenerator\n", "私有导入"),
    ("import agentgenerator.llm as llm\n", "私有导入"),
    ("from agentgenerator.compiler import codegen\n", "私有导入"),
    ("import requests\n", "非白名单依赖 requests"),
    ("import fastapi\n", "非白名单依赖 fastapi"),
    ("from langchain_openai import ChatOpenAI\n", "非白名单依赖 langchain_openai"),
    ("import yaml\n", "非白名单依赖 yaml"),
    ("import importlib\n", "禁止导入 importlib"),
    ("import importlib.util\n", "禁止导入 importlib.util"),
    ("from importlib import import_module\n", "禁止导入 importlib"),
    ("import runpy\n", "禁止导入 runpy"),
    ("import builtins\n", "禁止导入 builtins"),
    ("__import__('os')\n", "禁止使用 __import__"),
    ("loader = __import__\n", "禁止使用 __import__"),
    ("eval('1')\n", "禁止使用 eval"),
    ("exec('x = 1')\n", "禁止使用 exec"),
    ("compile('1', 's', 'eval')\n", "禁止使用 compile"),
    ("f = eval\n", "禁止使用 eval"),
    ("__builtins__['eval']('1')\n", "禁止使用 __builtins__"),
    ("import os\nos.__builtins__\n", "禁止访问 .__builtins__"),
    ("getattr(object, '__import__')\n", "禁止以字符串引用 __import__"),
    ("def f():\n    import agentgenerator\n", "私有导入"),      # 函数内的延迟导入同样拦截
    ("try:\n    import requests\nexcept ImportError:\n    pass\n", "非白名单依赖"),
])
def test_violations_are_blocked_with_location(code, reason):
    violations = check_source(code, "agent/evil.py")
    assert violations and any(reason in v.reason for v in violations), violations
    assert all(str(v).startswith("agent/evil.py:") for v in violations)


def test_extras_are_opt_in():
    code = "import psycopg\nimport opentelemetry.trace\nimport jsonschema\nimport mcp\n"
    assert len(check_source(code)) == 4
    assert check_source(code, extras=["persist", "otel", "schema", "mcp"]) == []
    assert len(check_source(code, extras=["otel"])) == 3
    assert allowed_roots() >= CORE_THIRD_PARTY
    with pytest.raises(ValueError):
        allowed_roots(["gpu"])


@pytest.mark.parametrize("code", ["import agentgenerator\n", "import requests\n", "import fastapi\n",
                                  "import importlib\n", "_os = __import__('os')\n"])
def test_injected_violation_in_generated_package_is_caught(compiled_cpic, tmp_path, code):
    bot = tmp_path / "bot"
    shutil.copytree(compiled_cpic.output_dir, bot, ignore=shutil.ignore_patterns("__pycache__"))
    target = bot / "agent" / "runtime_lib" / "nodes.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n" + code, encoding="utf-8")
    line = target.read_text(encoding="utf-8").count("\n")
    violations = check_package(bot)
    assert [(v.path, v.line) for v in violations] == [(str(target), line)], format_violations(violations)
    # 生成包自带的烟雾测试用的是同一份规则：同样失败
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "tests/test_generated_smoke.py", "-k", "whitelist"], cwd=bot,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 1 and f"nodes.py:{line}:" in proc.stdout, proc.stdout[-2000:]


def test_syntax_error_is_reported():
    (violation,) = check_source("def broken(:\n", "agent/bad.py")
    assert violation.line == 1 and "语法错误" in violation.reason


# =============================================================================
# CLI
# =============================================================================
def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=180, cwd=REPO)


def test_cli_compile_sample_with_self_test_passes():
    proc = _cli("--compile-sample", "cpic", "--self-test")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "import 白名单检查通过" in proc.stdout and "全部被拦下" in proc.stdout


def test_cli_reports_violations_and_exits_nonzero(compiled_cpic, tmp_path):
    bot = tmp_path / "bot"
    shutil.copytree(compiled_cpic.output_dir, bot, ignore=shutil.ignore_patterns("__pycache__"))
    evil = bot / "agent" / "custom" / "__init__.py"
    evil.write_text('"""custom"""\nimport requests\nimport agentgenerator.llm\n', encoding="utf-8")
    proc = _cli(str(bot))
    assert proc.returncode == 1
    assert f"{evil}:2: 非白名单依赖 requests" in proc.stdout
    assert f"{evil}:3: 私有导入 agentgenerator.llm" in proc.stdout
    assert _cli(str(compiled_cpic.output_dir)).returncode == 0
    assert _cli(str(bot), "--extras", "gpu").returncode != 0
