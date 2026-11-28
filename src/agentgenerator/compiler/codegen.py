"""AgentSpec → ``generated/<bot_name>/`` LangGraph 代码包。

产物::

    generated/<bot_name>/
    ├── agent/
    │   ├── __init__.py        # build_graph(deps) -> 未编译 StateGraph
    │   ├── deps.py            # AgentDeps 插槽
    │   ├── state.py           # 按 state_fields 生成的 State
    │   ├── graph.py           # 节点与边（决策边 / 结果边 / 顺序边）
    │   ├── nodes/             # 每个 Spec 节点一个文件，标注 Spec 节点 ID 与上游出处
    │   ├── tools/             # 绑定好的 OpenAPI 操作
    │   ├── prompts/           # 人设、边界、节点指令
    │   ├── runtime_lib/       # vendor 进来的公共节点库（零私有依赖）
    │   └── custom/            # 受保护扩展区（重新生成时不覆盖）
    ├── tests/test_generated_smoke.py
    ├── spec.yaml
    ├── README.md
    └── .managed_manifest.json # 受管文件 SHA-256
"""
from __future__ import annotations

import ast
import hashlib
import json
import pprint
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentgenerator import __version__
from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import EdgeKind, ExecutionType
from agentgenerator.models.spec import SYSTEM_FIELDS, AgentSpec, SpecNode, StateField, validate_spec

__all__ = ["compile_spec", "CompileResult", "ManagedFilesModifiedError", "SpecValidationError", "MANIFEST_NAME"]

MANIFEST_NAME = ".managed_manifest.json"
RUNTIME_LIB_SRC = Path(__file__).parent / "runtime_lib"
PROTECTED_PREFIX = "agent/custom/"
HEADER = "# 由 agentgenerator {version} 根据 spec.yaml 生成（Spec 内容哈希 {short}）。请勿手改：定制逻辑放在 agent/custom/。\n"


class SpecValidationError(ValueError):
    def __init__(self, diagnostics: list[Diagnostic]):
        self.diagnostics = diagnostics
        errors = [d for d in diagnostics if d.level == "error"]
        super().__init__("Spec 校验未通过：" + "；".join(f"{d.code}({d.node_id or d.edge_id or '-'}): {d.message}" for d in errors))


class ManagedFilesModifiedError(RuntimeError):
    def __init__(self, files: list[str], output_dir: Path):
        self.files = files
        self.output_dir = output_dir
        super().__init__(f"检测到受管文件被人工修改，拒绝覆盖（如确认覆盖请传 force=True）：{files}")


@dataclass
class CompileResult:
    bot_name: str
    output_dir: Path
    agent_dir: Path
    spec_hash: str
    written: list[str] = field(default_factory=list)
    protected_kept: list[str] = field(default_factory=list)
    removed_stale: list[str] = field(default_factory=list)
    forced_overwrites: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 渲染工具
# ---------------------------------------------------------------------------
def _py(value: Any, indent: int = 0) -> str:
    text = pprint.pformat(value, width=100, sort_dicts=False)
    return text.replace("\n", "\n" + " " * indent)


def _triple(text: str) -> str:
    body = text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    if body.endswith('"'):
        body = body[:-1] + '\\"'
    return '"""' + body + '"""'


def _sha(content: str | bytes) -> str:
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()


def _snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"[^0-9a-zA-Z_]", "_", s).lower().strip("_")
    return s if s and not s[0].isdigit() else f"op_{s}"


_TYPE_MAP = {"str": "str", "int": "int", "float": "float", "bool": "bool", "date": "str",
             "dict": "dict[str, Any]", "list": "list[Any]", "any": "Any"}


def _annotation(f: StateField) -> str:
    if f.enum:
        return f"Literal[{', '.join(repr(v) for v in f.enum)}] | None"
    base = _TYPE_MAP[f.type]
    return base if base == "Any" else f"{base} | None"


def _node_doc(node: SpecNode, kind_label: str, extra: str = "") -> str:
    src = node.source
    lines = [
        f"{kind_label}「{node.name}」",
        "",
        f"Spec 节点 ID : {node.id}",
        f"上游节点     : {src.node_id or '-'}（step_key={src.step_key or '-'}）",
    ]
    if src.raw_label and src.raw_label != node.name:
        lines.append(f"上游原文     : {src.raw_label}")
    if src.business_type or src.kind or src.role:
        lines.append(f"业务类型/结构 : type={src.business_type or '-'} kind={src.kind or '-'} role={src.role or '-'}")
    if node.needs_review:
        lines.append("待审核       : 是（上游未采纳或信息不全，请业务确认）")
    if extra:
        lines.append(extra)
    return _triple("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# 各文件模板
# ---------------------------------------------------------------------------
def _render_init(spec: AgentSpec, spec_hash: str) -> str:
    title = f"{spec.bot.display_name or spec.bot.name} —— LangGraph 代码包（由 agentgenerator 生成）。"
    usage = (
        "\n\n用法::\n\n"
        "    from langgraph.checkpoint.memory import MemorySaver\n"
        "    from agent import AgentDeps, build_graph\n\n"
        "    deps = AgentDeps(llm=my_chat_model, checkpointer=MemorySaver())\n"
        "    app = build_graph(deps).compile(checkpointer=deps.checkpointer)  # 或作为子图嵌入外部 StateGraph\n"
        "    app.invoke({'user_input': '...'}, {'configurable': {'thread_id': 't1'}})\n"
    )
    return f'''{_triple(title + usage)}
from .deps import SECRET_REFS, AgentDeps
from .graph import ENTRY_NODE, build_graph, compile_graph
from .state import FIELD_SPECS, AgentState

BOT_NAME = {spec.bot.name!r}
SPEC_REVISION = {spec.revision!r}
SPEC_HASH = {spec_hash!r}

__all__ = [
    "AgentDeps",
    "AgentState",
    "BOT_NAME",
    "ENTRY_NODE",
    "FIELD_SPECS",
    "SECRET_REFS",
    "SPEC_HASH",
    "SPEC_REVISION",
    "build_graph",
    "compile_graph",
]
'''


def _render_deps(spec: AgentSpec) -> str:
    refs = sorted({c.secret_ref for c in spec.capabilities if c.secret_ref})
    endpoints = {c.id: c.base_url for c in spec.capabilities}
    return f'''"""统一外接插槽（依赖注入）：模型、存档器、长期记忆、HTTP、密钥、检索、人工确认、追踪。

生成代码只通过这里拿外部依赖，嵌入外部工程时按需注入即可；凭证只经 secrets 注入，绝不写进代码。
"""
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import httpx

# 本 Bot 用到的凭证引用名（值从环境变量 / 密钥服务注入）
SECRET_REFS: tuple[str, ...] = {tuple(refs)!r}

# 能力默认地址（来自 Spec；切换环境时用 AgentDeps.endpoints 覆盖）
DEFAULT_ENDPOINTS: dict[str, str] = {_py(endpoints, 4)}


@dataclass
class AgentDeps:
    llm: Any = None
    """LangChain ChatModel（OpenAI-compatible：DeepSeek / 本地 Qwen 等），需支持 .invoke(messages)。"""
    checkpointer: Any = None
    """LangGraph Checkpointer（如 MemorySaver），人工节点 interrupt() / Command(resume=...) 依赖它。"""
    store: Any = None
    """LangGraph Store（长期记忆，预留插槽）。"""
    http_client: Any = None
    """httpx.Client；为空时按需创建。"""
    secrets: Mapping[str, str] = field(default_factory=dict)
    """secret_ref -> 凭证值。"""
    retriever: Any = None
    """知识检索（预留插槽）。"""
    confirm_hook: Callable[[dict], Any] | None = None
    """人工确认回调；为空时人工节点使用 interrupt() 暂停等待 Command(resume=...)。"""
    tracer: Callable[[dict], None] | None = None
    """链路追踪回调，接收已脱敏的结构化事件。"""
    endpoints: Mapping[str, str] = field(default_factory=dict)
    """capability_id -> base_url 覆盖。"""
    http_timeout_s: float = 10.0

    def get_http_client(self) -> httpx.Client:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=self.http_timeout_s)
        return self.http_client

    @staticmethod
    def secrets_from_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
        """按 SECRET_REFS 从环境变量读取凭证。"""
        env = os.environ if environ is None else environ
        return {{ref: env[ref] for ref in SECRET_REFS if env.get(ref)}}
'''


def _render_state(spec: AgentSpec) -> str:
    lines = [
        '"""Agent State：只包含工作流实际读写的字段（本体按需投影）+ 系统字段。"""',
        "import operator",
        "from typing import Annotated, Any, Literal, TypedDict  # noqa: F401",
        "",
        "",
        "def merge_dict(left: dict | None, right: dict | None) -> dict:",
        "    return {**(left or {}), **(right or {})}",
        "",
        "",
        "class AgentState(TypedDict, total=False):",
        "    # ---- 系统字段 ----",
        "    user_input: str  # 用户本轮输入",
        "    api_outcomes: Annotated[dict[str, str], merge_dict]  # 接口节点结果 {node_id: outcome}（结果边路由依据）",
        "    errors: Annotated[list[dict[str, Any]], operator.add]  # 运行期非致命错误",
        "    # ---- 业务字段 ----",
    ]
    for f in spec.state_fields:
        comment = f.description + (f"  [本体: {f.ontology_ref}]" if f.ontology_ref else "")
        lines.append(f"    {f.name}: {_annotation(f)}" + (f"  # {comment}" if comment else ""))
    specs = {**{k: v for k, v in SYSTEM_FIELDS.items()},
             **{f.name: f.model_dump(exclude={"name"}, exclude_none=True) for f in spec.state_fields}}
    lines += ["", "", "# 字段声明（Agent 节点据此校正大模型输出：类型 / 枚举）",
              f"FIELD_SPECS: dict[str, dict[str, Any]] = {_py(specs)}", ""]
    return "\n".join(lines)


def _render_prompts(spec: AgentSpec) -> str:
    profile = spec.bot.profile.strip() or f"你是「{spec.bot.display_name or spec.bot.name}」。"
    system = profile
    if spec.bot.boundaries:
        system += "\n\n【边界（必须遵守）】\n" + "\n".join(f"- {b}" for b in spec.bot.boundaries)
    return f'''"""人设、边界与 SOP 提示词。"""

BOT_DISPLAY_NAME = {spec.bot.display_name!r}

SYSTEM_PROMPT = {_triple(system)}
'''


def _render_tools(spec: AgentSpec) -> dict[str, str]:
    files = {"agent/tools/__init__.py": '"""绑定好的接口调用工具（按能力分文件）。"""\n'}
    for cap in spec.capabilities:
        capability = {"id": cap.id, "title": cap.title, "base_url": cap.base_url, "auth": cap.auth,
                      "secret_ref": cap.secret_ref}
        ops = {o.operation_id: {"operation_id": o.operation_id, "method": o.method, "path": o.path,
                                "summary": o.summary, "path_params": o.path_params, "query_params": o.query_params}
               for o in cap.operations}
        funcs = []
        for o in cap.operations:
            params = [*o.path_params, *o.query_params]
            sig = ", ".join(["deps: Any", *(["*"] if params else []), *[f"{p}: Any" for p in o.path_params],
                             *[f"{p}: Any = None" for p in o.query_params]])
            pp = "{" + ", ".join(f"{p!r}: {p}" for p in o.path_params) + "}"
            qp = "{" + ", ".join(f"{p!r}: {p}" for p in o.query_params) + "}"
            funcs.append(f'''

def {_snake(o.operation_id)}({sig}) -> ApiResult:
    """{o.method} {o.path} —— {o.summary or o.operation_id}"""
    return call(deps, {o.operation_id!r}, path_params={pp}, query_params={qp})''')
        files[f"agent/tools/{cap.id}.py"] = f'''"""能力「{cap.title or cap.id}」（OpenAPI）绑定。凭证只通过 deps.secrets[{cap.secret_ref!r}] 注入。"""
from typing import Any, Mapping

from ..runtime_lib.http import ApiResult, call_operation

CAPABILITY: dict[str, Any] = {_py(capability)}

OPERATIONS: dict[str, dict[str, Any]] = {_py(ops)}


def call(deps: Any, operation_id: str, *, path_params: Mapping[str, Any] | None = None,
         query_params: Mapping[str, Any] | None = None, timeout: float = 10.0) -> ApiResult:
    """直接调用某个操作（供 custom/ 扩展或调试使用）。"""
    op = OPERATIONS[operation_id]
    base_url = (deps.endpoints or {{}}).get(CAPABILITY["id"]) or CAPABILITY["base_url"]
    headers = {{}}
    token = (deps.secrets or {{}}).get(CAPABILITY["secret_ref"] or "")
    if CAPABILITY["auth"] == "bearer" and token:
        headers["Authorization"] = f"Bearer {{token}}"
    return call_operation(deps.get_http_client(), method=op["method"], base_url=base_url, path=op["path"],
                          path_params=path_params, query_params=query_params, headers=headers, timeout=timeout)
''' + "".join(funcs) + "\n"
    return files


def _render_node(spec: AgentSpec, node: SpecNode) -> str:
    et = node.execution_type
    if et is ExecutionType.rule:
        rule = node.rule
        assert rule is not None
        assignments = [(a.field, a.expr) for a in rule.assignments]
        extra = f"规则说明     : {rule.description}" if rule.description else ""
        body = "\n".join(f"    ({f!r}, {e!r})," for f, e in assignments)
        return f'''{_node_doc(node, "规则节点（安全表达式，毫秒级确定性判断，不调大模型）", extra)}
from ..deps import AgentDeps
from ..runtime_lib.nodes import make_rule_node

NODE_ID = {node.id!r}

# (写入字段, 安全表达式)：按顺序求值，后一条可引用前一条结果
ASSIGNMENTS: list[tuple[str, str]] = [
{body}
]


def build(deps: AgentDeps):
    return make_rule_node(NODE_ID, ASSIGNMENTS, deps)
'''
    if et is ExecutionType.api:
        api = node.api
        assert api is not None
        cap = spec.capability(api.capability)
        op = cap.operation(api.operation_id) if cap else None
        extra = f"接口         : {op.method} {op.path}（{api.capability}.{api.operation_id}）" if op else ""
        return f'''{_node_doc(node, "接口节点（确定性 HTTP 调用，按 success / not_found / error 等结果边路由）", extra)}
from ..deps import AgentDeps
from ..runtime_lib.nodes import make_api_node
from ..tools.{api.capability} import CAPABILITY, OPERATIONS

NODE_ID = {node.id!r}
OPERATION_ID = {api.operation_id!r}
# 参数名 -> 安全表达式（基于 State 求值）
PATH_PARAMS: dict[str, str] = {_py(api.path_params)}
QUERY_PARAMS: dict[str, str] = {_py(api.query_params)}
RESULT_FIELD = {api.result_field!r}
TIMEOUT_S = {api.timeout_s!r}


def build(deps: AgentDeps):
    return make_api_node(
        NODE_ID,
        capability=CAPABILITY,
        operation=OPERATIONS[OPERATION_ID],
        path_params=PATH_PARAMS,
        query_params=QUERY_PARAMS,
        result_field=RESULT_FIELD,
        timeout_s=TIMEOUT_S,
        deps=deps,
    )
'''
    if et is ExecutionType.agent:
        agent = node.agent
        assert agent is not None
        return f'''{_node_doc(node, "Agent 节点（受控大模型：只能写入 WRITES 中的字段，无法改变流程走向）")}
from ..deps import AgentDeps
from ..prompts import SYSTEM_PROMPT
from ..runtime_lib.nodes import make_agent_node
from ..state import FIELD_SPECS

NODE_ID = {node.id!r}
INSTRUCTION = {_triple(agent.instruction.strip())}
READS: list[str] = {_py(agent.reads)}
WRITES: list[str] = {_py(agent.writes)}
MAX_ATTEMPTS = {agent.max_attempts!r}


def build(deps: AgentDeps):
    return make_agent_node(
        NODE_ID,
        system_prompt=SYSTEM_PROMPT,
        instruction=INSTRUCTION,
        reads=READS,
        writes=WRITES,
        field_specs=FIELD_SPECS,
        deps=deps,
        max_attempts=MAX_ATTEMPTS,
    )
'''
    human = node.human
    assert human is not None
    return f'''{_node_doc(node, "人工确认节点（interrupt() 暂停 → checkpointer 存档 → Command(resume=...) 恢复）")}
from ..deps import AgentDeps
from ..runtime_lib.nodes import make_human_node

NODE_ID = {node.id!r}
TITLE = {human.title!r}
SHOW_FIELDS: list[str] = {_py(human.show_fields)}
DECISION_FIELD = {human.decision_field!r}


def build(deps: AgentDeps):
    return make_human_node(NODE_ID, title=TITLE, show_fields=SHOW_FIELDS, decision_field=DECISION_FIELD, deps=deps)
'''


def _render_graph(spec: AgentSpec) -> str:
    g = spec.graph
    names = {n.id: n.name for n in g.nodes}
    imports = ", ".join(n.id for n in g.nodes)
    out: list[str] = [
        _triple(f"「{spec.bot.display_name or spec.bot.name}」流程图（{len(g.nodes)} 个节点，{len(g.edges)} 条边）。"
                "\n\n决策边：按业务条件分流（安全表达式）；结果边：按接口结果分叉；顺序边：无条件。\n"),
        "from langgraph.graph import END, START, StateGraph",
        "",
        "from .deps import AgentDeps",
        "from .nodes import " + imports,
        "from .runtime_lib.nodes import make_decision_router, make_outcome_router",
        "from .state import AgentState",
        "",
        "try:  # 受保护扩展区：在 agent/custom/__init__.py 中定义 extend_graph(graph, deps) 即可追加逻辑",
        "    from .custom import extend_graph as _extend_graph",
        "except ImportError:",
        "    _extend_graph = None",
        "",
        f"ENTRY_NODE = {g.entry!r}",
        "",
        "",
        "def build_graph(deps: AgentDeps) -> StateGraph:",
        '    """构建未编译的 StateGraph：可直接 .compile(checkpointer=...)，也可作为子图嵌入外部工程。"""',
        "    graph = StateGraph(AgentState)",
        "",
        "    # ---- 节点 ----",
    ]
    for n in g.nodes:
        out.append(f"    graph.add_node({n.id!r}, {n.id}.build(deps))  # {n.execution_type.value}: {n.name}")
    out += ["", "    graph.add_edge(START, ENTRY_NODE)", "", "    # ---- 边 ----"]

    def target(t: str) -> str:
        return "END" if t == "__end__" else repr(t)

    for n in g.nodes:
        edges = g.out_edges(n.id)
        if not edges:
            out.append(f"    graph.add_edge({n.id!r}, END)  # 「{n.name}」为终点")
            continue
        kinds = {e.kind for e in edges}
        if kinds == {EdgeKind.sequence}:
            e = edges[0]
            out.append(f"    graph.add_edge({n.id!r}, {e.target!r})  # 顺序边：{n.name} → {names[e.target]}")
            continue
        if EdgeKind.outcome in kinds or n.execution_type is ExecutionType.api:
            mapping: dict[str, str] = {}
            for e in edges:
                outcome = e.outcome or "success"
                mapping.setdefault(outcome, e.target)
            dests = list(dict.fromkeys(mapping.values()))
            if "success" not in mapping or "error" not in mapping:
                dests.append("__end__")
            out += [
                f"    # 结果边：{n.name}（" + "，".join(f"{k}→{names[v]}" for k, v in mapping.items()) + "）",
                "    graph.add_conditional_edges(",
                f"        {n.id!r},",
                f"        make_outcome_router({n.id!r}, {_py(mapping, 8)}, fallback=None, deps=deps),",
                f"        [{', '.join(target(d) for d in dests)}],",
                "    )",
            ]
            continue
        branches = [e for e in edges if e.kind is EdgeKind.decision and not e.is_default]
        default = next((e for e in edges if e.kind is EdgeKind.decision and e.is_default), None)
        dests = list(dict.fromkeys([*(e.target for e in branches), *([default.target] if default else [])]))
        if default is None:
            dests.append("__end__")
        out += [
            f"    # 决策边：{n.name}",
            "    graph.add_conditional_edges(",
            f"        {n.id!r},",
            "        make_decision_router(",
            f"            {n.id!r},",
            "            [",
        ]
        for e in branches:
            out.append(f"                ({e.id!r}, {e.condition!r}, {e.target!r}),  # {e.label or ''} → {names[e.target]}")
        out += [
            "            ],",
            f"            default={repr(default.target) if default else 'None'},"
            + (f"  # {default.label or '兜底'} → {names[default.target]}" if default else ""),
            "            deps=deps,",
            "        ),",
            f"        [{', '.join(target(d) for d in dests)}],",
            "    )",
        ]
    out += [
        "",
        "    if _extend_graph is not None:",
        "        _extend_graph(graph, deps)",
        "    return graph",
        "",
        "",
        "def compile_graph(deps: AgentDeps):",
        '    """便捷方法：使用 deps 中的 checkpointer / store 编译。"""',
        "    return build_graph(deps).compile(checkpointer=deps.checkpointer, store=deps.store)",
        "",
    ]
    return "\n".join(out)


def _render_smoke_test(spec: AgentSpec) -> str:
    node_ids = [n.id for n in spec.graph.nodes]
    return f'''"""自动生成的最小回归测试骨架（可在独立工程中直接运行：pytest tests/）。"""
import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from agent import ENTRY_NODE, AgentDeps, build_graph  # noqa: E402

EXPECTED_NODES = {_py(node_ids)}


def test_build_and_compile_graph():
    deps = AgentDeps(checkpointer=MemorySaver())
    graph = build_graph(deps)
    app = graph.compile(checkpointer=deps.checkpointer)
    nodes = set(app.get_graph().nodes)
    assert set(EXPECTED_NODES) <= nodes
    assert ENTRY_NODE in nodes


def test_agent_package_has_no_private_imports():
    for path in (ROOT / "agent").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] if node.level == 0 else []
            else:
                continue
            assert not any(n.split(".")[0] == "agentgenerator" for n in names), path
'''


def _render_readme(spec: AgentSpec, spec_hash: str) -> str:
    rows = "\n".join(f"| `{n.id}` | {n.execution_type.value} | {n.name} | {n.source.step_key or '-'} |" for n in spec.graph.nodes)
    refs = ", ".join(f"`{c.secret_ref}`" for c in spec.capabilities if c.secret_ref) or "无"
    return f"""# {spec.bot.display_name or spec.bot.name}

由 agentgenerator {__version__} 根据 `spec.yaml`（revision {spec.revision}，内容哈希 `{spec_hash[:12]}`）生成。

- `agent/` 可直接拷走嵌入任何 LangGraph 工程，只依赖 `langgraph`、`httpx`（Agent 节点另需注入一个 LangChain ChatModel）。
- 定制逻辑请放在 `agent/custom/`（重新生成不会覆盖）；其余文件受哈希保护，手改后重新生成会被拒绝。
- 凭证引用：{refs}（通过 `AgentDeps.secrets` 注入，切换环境地址用 `AgentDeps.endpoints`）。

| Spec 节点 | 类型 | 名称 | 上游 step_key |
| --- | --- | --- | --- |
{rows}
"""


CUSTOM_INIT = '''"""受保护的开发者扩展区：重新生成时不会覆盖本目录下的任何文件。

可选钩子（定义后 graph.py 会自动调用）::

    def extend_graph(graph, deps):
        # 例如追加节点、包装已有节点、挂接自定义工具
        ...
"""
'''


def render_package(spec: AgentSpec) -> dict[str, str]:
    """返回 {相对路径: 文件内容}（不含受保护的 custom/ 初始文件）。"""
    spec_hash = spec.content_hash()
    header = HEADER.format(version=__version__, short=spec_hash[:12])
    files: dict[str, str] = {
        "agent/__init__.py": _render_init(spec, spec_hash),
        "agent/deps.py": _render_deps(spec),
        "agent/state.py": _render_state(spec),
        "agent/graph.py": _render_graph(spec),
        "agent/prompts/__init__.py": _render_prompts(spec),
        "agent/nodes/__init__.py": '"""节点实现（每个 Spec 节点一个模块）。"""\n',
        **_render_tools(spec),
    }
    for node in spec.graph.nodes:
        files[f"agent/nodes/{node.id}.py"] = _render_node(spec, node)
    files = {path: header + content for path, content in files.items()}
    for src in sorted(RUNTIME_LIB_SRC.glob("*.py")):
        files[f"agent/runtime_lib/{src.name}"] = (
            "# vendored from agentgenerator runtime_lib（零私有依赖，请勿手改）\n" + src.read_text(encoding="utf-8"))
    files["tests/__init__.py"] = ""
    files["tests/test_generated_smoke.py"] = header + _render_smoke_test(spec)
    files["spec.yaml"] = f"# 生成这份代码的 Spec 快照（revision {spec.revision}）\n" + spec.to_yaml()
    files["README.md"] = _render_readme(spec, spec_hash)
    for path, content in files.items():
        if path.endswith(".py"):
            try:
                ast.parse(content)
            except SyntaxError as exc:  # pragma: no cover - 生成器缺陷保护
                raise RuntimeError(f"生成的 {path} 存在语法错误: {exc}") from exc
    return files


def compile_spec(spec: AgentSpec, output_root: str | Path = "generated", *, force: bool = False) -> CompileResult:
    """编译 Spec 到 ``<output_root>/<bot_name>/``。受管文件被手改时拒绝覆盖（除非 force=True）。"""
    diagnostics = validate_spec(spec)
    if any(d.level == "error" for d in diagnostics):
        raise SpecValidationError(diagnostics)

    out = Path(output_root) / spec.bot.name
    manifest_path = out / MANIFEST_NAME
    old_files: dict[str, str] = {}
    modified: list[str] = []
    if manifest_path.exists():
        old_files = json.loads(manifest_path.read_text(encoding="utf-8")).get("files", {})
        for rel, digest in sorted(old_files.items()):
            path = out / rel
            if not path.exists():
                modified.append(f"{rel} (已删除)")
            elif _sha(path.read_bytes()) != digest:
                modified.append(rel)
    elif (out / "agent").exists():
        modified = ["agent/ (目录已存在但没有受管清单)"]
    if modified and not force:
        raise ManagedFilesModifiedError(modified, out)

    files = render_package(spec)
    result = CompileResult(bot_name=spec.bot.name, output_dir=out, agent_dir=out / "agent",
                           spec_hash=spec.content_hash(), forced_overwrites=modified if force else [])
    for rel in sorted(set(old_files) - set(files)):
        stale = out / rel
        if stale.exists() and not rel.startswith(PROTECTED_PREFIX):
            stale.unlink()
            result.removed_stale.append(rel)
    for rel, content in files.items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        result.written.append(rel)
    custom = out / "agent" / "custom" / "__init__.py"
    if custom.exists():
        result.protected_kept.append("agent/custom/__init__.py")
    else:
        custom.parent.mkdir(parents=True, exist_ok=True)
        custom.write_text(CUSTOM_INIT, encoding="utf-8")
    manifest = {
        "generator": "agentgenerator",
        "generator_version": __version__,
        "bot_name": spec.bot.name,
        "spec_revision": spec.revision,
        "spec_hash": result.spec_hash,
        "protected": [PROTECTED_PREFIX],
        "files": {rel: _sha(content) for rel, content in sorted(files.items())},
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
