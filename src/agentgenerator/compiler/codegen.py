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
    ├── tests/test_scenarios.py   # scenarios.yaml v1 参数化执行器（scenarios.yaml 本身非受管，重编译保留）
    ├── tests/_import_guard.py    # import 白名单门禁（与平台 CI 同一份规则）
    ├── spec.yaml
    ├── README.md
    └── .managed_manifest.json # 受管文件 SHA-256
"""
from __future__ import annotations

import ast
import hashlib
import json
import keyword
import os
import pprint
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agentgenerator import __version__
from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import EdgeKind, ExecutionType
from agentgenerator.models.spec import SYSTEM_FIELDS, AgentSpec, SpecNode, StateField, validate_spec

__all__ = [
    "compile_spec",
    "render_package",
    "CompileResult",
    "ManagedFilesModifiedError",
    "SpecValidationError",
    "UnsafeOutputPathError",
    "MANIFEST_NAME",
    "BUILDS_DIR",
    "rollback_publish",
]

MANIFEST_NAME = ".managed_manifest.json"
BUILDS_DIR = ".builds"          # 不可变构建目录：<output_root>/.builds/<bot>/<build_id>/
KEEP_BUILDS = 3                 # 至少保留最近 N 个构建（正在加载旧构建的读者不受影响）
BUILD_GC_GRACE_S = 120.0        # 构建目录被替换后至少保留这么久才回收
RUNTIME_LIB_SRC = Path(__file__).parent / "runtime_lib"
IMPORT_GUARD_SRC = Path(__file__).parent / "import_guard.py"
SCENARIOS_FILE = "tests/scenarios.yaml"   # 非受管数据文件：不进 SPEC_HASH / 受管清单，重编译时保留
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
    build_dir: Path | None = None          # 本次发布的不可变构建目录
    previous_build: Path | None = None     # 发布前指针指向的构建（回滚用；首次发布为 None）


# ---------------------------------------------------------------------------
# 渲染工具
# ---------------------------------------------------------------------------
def _py(value: Any, indent: int = 0) -> str:
    text = pprint.pformat(value, width=100, sort_dicts=False)
    return text.replace("\n", "\n" + " " * indent)


def _triple(text: str) -> str:
    """把任意文本安全地放进三引号字符串（docstring）：转义反斜杠、所有双引号与除换行 / 制表外的不可打印字符。"""
    out: list[str] = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch in "\n\t" or ch.isprintable():
            out.append(ch)
        else:  # \r、\x00、\u2028 等：写成转义序列，不让它们改变源码结构
            out.append(ch.encode("unicode_escape").decode("ascii"))
    return '"""' + "".join(out) + '"""'


def _comment(text: Any, limit: int = 120) -> str:
    """生成代码注释里的用户文本：剥离 \\r / \\n 等所有换行与控制字符，避免逃逸出注释形成可执行语句。"""
    flat = "".join(ch if ch.isprintable() else " " for ch in str(text if text is not None else ""))
    flat = re.sub(r"\s+", " ", flat).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _safe_ident(name: str, taken: set[str], prefix: str = "p") -> str:
    """把任意参数名 / 操作名映射成不与已占用名字冲突的安全 ASCII 标识符（绝不把原始名字裸拼进代码）。"""
    base = re.sub(r"[^0-9a-zA-Z_]", "_", name)
    base = re.sub(r"_+", "_", base).strip("_") or prefix
    if base[0].isdigit() or keyword.iskeyword(base) or base.startswith("_"):
        base = f"{prefix}_{base}"
    candidate, n = base, 2
    while candidate in taken or keyword.iskeyword(candidate):
        candidate, n = f"{base}_{n}", n + 1
    taken.add(candidate)
    return candidate


def _sha(content: str | bytes) -> str:
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)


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
        f"{kind_label}「{_comment(node.name)}」",
        "",
        f"Spec 节点 ID : {node.id}",
        f"上游节点     : {src.node_id or '-'}（step_key={src.step_key or '-'}）",
    ]
    if src.raw_label and src.raw_label != node.name:
        lines.append(f"上游原文     : {src.raw_label}")
    if src.business_type or src.kind or src.role:
        lines.append(f"业务类型/结构 : type={src.business_type or '-'} kind={src.kind or '-'} role={src.role or '-'}")
    if src.class_id or src.class_label:
        lines.append(f"本体类       : {src.class_label or '-'}（classId={src.class_id or '-'}）")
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
from .state import FIELD_SPECS, SYSTEM_FIELD_NAMES, AgentState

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
    "SYSTEM_FIELD_NAMES",
    "build_graph",
    "compile_graph",
]
'''


def _render_deps(spec: AgentSpec, allow_write_methods: bool = False) -> str:
    refs = sorted({c.secret_ref for c in spec.capabilities if c.secret_ref})
    endpoints = {c.id: c.base_url for c in spec.capabilities}
    return f'''"""统一外接插槽（依赖注入）：模型、存档器、长期记忆、HTTP、密钥、检索、人工确认、追踪、出站策略。

生成代码只通过这里拿外部依赖，嵌入外部工程时按需注入即可；凭证只经 secrets 注入，绝不写进代码。
"""
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Mapping

import httpx

from .runtime_lib.http import default_allowed_hosts, url_origin

# 本 Bot 用到的凭证引用名（值从环境变量 / 密钥服务注入）
SECRET_REFS: tuple[str, ...] = {tuple(refs)!r}

# 能力默认地址（来自 Spec；切换环境时用 AgentDeps.endpoints 覆盖）
DEFAULT_ENDPOINTS: dict[str, str] = {_py(endpoints, 4)}

# 是否允许非只读 HTTP 方法（编译期决定；M1/M2 为 False，M3 写操作显式开启）
ALLOW_WRITE_METHODS: bool = {bool(allow_write_methods)!r}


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
    allowed_hosts: Collection[str] | None = None
    """出站主机白名单；为空时 = 本地回环 + DEFAULT_ENDPOINTS + endpoints 中的主机。不在白名单的请求直接拒绝。"""
    allow_write_methods: bool = ALLOW_WRITE_METHODS
    """是否允许 POST / PUT / PATCH / DELETE 等写方法。"""
    secret_origins: Mapping[str, Collection[str]] | None = None
    """secret_ref -> 允许携带该凭证的目标 origin（scheme://host:port）。为空时 = 该能力自身的地址
    （DEFAULT_ENDPOINTS / endpoints）。多个服务共用主机时请显式配置，防止 A 服务的凭证被配到 B 服务上发出去。"""
    business_now: Any = None
    """只读业务时钟：datetime / date / ISO 字符串，或返回它们的无参可调用。表达式 today() 读它；为空时回退系统当前日期
    （固定后可让 scenarios.yaml 回放与断点重放保持确定性）。"""
    business_tz: str | None = None
    """业务时区（IANA 名，如 "Asia/Shanghai"）；带时区的 business_now / 系统时间按该时区取日期。"""

    def get_http_client(self) -> httpx.Client:
        if self.http_client is None:
            self.http_client = httpx.Client(timeout=self.http_timeout_s)
        return self.http_client

    def outbound_hosts(self) -> frozenset[str]:
        if self.allowed_hosts is not None:
            return frozenset(h.lower() for h in self.allowed_hosts)
        return default_allowed_hosts([*DEFAULT_ENDPOINTS.values(), *(self.endpoints or {{}}).values()])

    def credential_origins(self, capability_id: str, secret_ref: str | None) -> frozenset[str]:
        if not secret_ref:
            return frozenset()
        if self.secret_origins is not None:
            urls = list(self.secret_origins.get(secret_ref, ()))
        else:
            urls = [DEFAULT_ENDPOINTS.get(capability_id, ""), (self.endpoints or {{}}).get(capability_id, "")]
        return frozenset(o for o in map(url_origin, urls) if o)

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
        comment = _comment(f.description + (f"  [本体: {f.ontology_ref}]" if f.ontology_ref else ""))
        lines.append(f"    {f.name}: {_annotation(f)}" + (f"  # {comment}" if comment else ""))
    specs = {**{k: v for k, v in SYSTEM_FIELDS.items()},
             **{f.name: f.model_dump(exclude={"name"}, exclude_none=True) for f in spec.state_fields}}
    lines += ["", "", "# 系统字段：只由运行时维护，节点与外部输入都不能写",
              f"SYSTEM_FIELD_NAMES: tuple[str, ...] = {tuple(SYSTEM_FIELDS)!r}",
              "", "# 字段声明（Agent 节点据此校正大模型输出：类型 / 枚举；托管运行时据此校验外部输入）",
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


_TOOL_MODULE_NAMES = {"Any", "Mapping", "ApiResult", "call_operation", "outbound_policy", "CAPABILITY",
                      "OPERATIONS", "call"}


def _render_tools(spec: AgentSpec) -> dict[str, str]:
    files = {"agent/tools/__init__.py": '"""绑定好的接口调用工具（按能力分文件）。"""\n'}
    for cap in spec.capabilities:
        capability = {"id": cap.id, "title": cap.title, "base_url": cap.base_url, "auth": cap.auth,
                      "secret_ref": cap.secret_ref}
        ops = {o.operation_id: {"operation_id": o.operation_id, "method": o.method, "path": o.path,
                                "summary": o.summary, "path_params": o.path_params, "query_params": o.query_params}
               for o in cap.operations}
        funcs = []
        func_names = set(_TOOL_MODULE_NAMES)
        for o in cap.operations:
            fname = _safe_ident(_snake(o.operation_id).lower(), func_names, prefix="op")
            # 参数名可能是 X-Request-Id / page[size] / from 等：映射成安全标识符，原始名只以 repr 出现在字典键里
            arg_names: set[str] = {"deps"}
            path_args = [(p, _safe_ident(p, arg_names)) for p in o.path_params]
            query_args = [(p, _safe_ident(p, arg_names)) for p in o.query_params]
            sig = ", ".join(["deps: Any", *(["*"] if path_args or query_args else []),
                             *[f"{a}: Any" for _, a in path_args], *[f"{a}: Any = None" for _, a in query_args]])
            pp = "{" + ", ".join(f"{p!r}: {a}" for p, a in path_args) + "}"
            qp = "{" + ", ".join(f"{p!r}: {a}" for p, a in query_args) + "}"
            mapping = [f"{p} -> {a}" for p, a in [*path_args, *query_args] if p != a]
            doc = f"{o.method} {o.path} —— {o.summary or o.operation_id}"
            if mapping:
                doc += "\n\n参数名映射（原名 -> 形参）：" + "，".join(mapping)
            funcs.append(f'''

def {fname}({sig}) -> ApiResult:
    {_triple(doc)}
    return call(deps, {o.operation_id!r}, path_params={pp}, query_params={qp})''')
        module_doc = (f"能力「{cap.title or cap.id}」（OpenAPI）绑定。凭证只通过 deps.secrets[{cap.secret_ref!r}] 注入，"
                      "且只发往出站白名单内的主机。")
        files[f"agent/tools/{cap.id}.py"] = f'''{_triple(module_doc)}
from typing import Any, Mapping

from ..runtime_lib.http import ApiResult, call_operation
from ..runtime_lib.nodes import outbound_policy

CAPABILITY: dict[str, Any] = {_py(capability)}

OPERATIONS: dict[str, dict[str, Any]] = {_py(ops)}


def call(deps: Any, operation_id: str, *, path_params: Mapping[str, Any] | None = None,
         query_params: Mapping[str, Any] | None = None, timeout: float = 10.0) -> ApiResult:
    """直接调用某个操作（供 custom/ 扩展或调试使用）。遵守只读方法与出站主机白名单。"""
    op = OPERATIONS[operation_id]
    base_url = (deps.endpoints or {{}}).get(CAPABILITY["id"]) or CAPABILITY["base_url"]
    headers = {{}}
    token = (deps.secrets or {{}}).get(CAPABILITY["secret_ref"] or "")
    if CAPABILITY["auth"] == "bearer" and token:
        headers["Authorization"] = f"Bearer {{token}}"
    allowed_hosts, allow_write, credential_origins = outbound_policy(deps, CAPABILITY)
    return call_operation(deps.get_http_client(), method=op["method"], base_url=base_url, path=op["path"],
                          path_params=path_params, query_params=query_params, headers=headers, timeout=timeout,
                          allowed_hosts=allowed_hosts, allow_write=allow_write,
                          credential_origins=credential_origins)
''' + "".join(funcs) + "\n"
    return files


def _render_node(spec: AgentSpec, node: SpecNode) -> str:
    et = node.execution_type
    if et is ExecutionType.rule:
        rule = node.rule
        assert rule is not None
        rows = []
        for a in rule.assignments:
            opts = {k: v for k, v in (("nullable", a.nullable), ("on_error", rule.effective_on_error(a)))
                    if v != {"nullable": False, "on_error": "halt"}[k]}
            rows.append(f"    ({a.field!r}, {a.expr!r}" + (f", {opts!r}" if opts else "") + "),")
        extra = f"规则说明     : {rule.description}" if rule.description else ""
        body = "\n".join(rows)
        return f'''{_node_doc(node, "规则节点（安全表达式，毫秒级确定性判断，不调大模型）", extra)}
from ..deps import AgentDeps
from ..runtime_lib.nodes import make_rule_node

NODE_ID = {node.id!r}

# (写入字段, 安全表达式[, {{nullable, on_error}}])：按顺序求值，后一条可引用前一条结果。
# 四态语义 ok / null_allowed / missing_input / eval_error；缺省 on_error="halt"（Fail-Closed：中断运行，不滑入兜底边）
ASSIGNMENTS: list[tuple] = [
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


def _node_alias(node_id: str) -> str:
    """节点模块在 graph.py 中的别名：统一加 ``_node_`` 前缀，避免与 graph / deps / END 等局部名冲突。"""
    return f"_node_{node_id}"


def _render_graph(spec: AgentSpec) -> str:
    g = spec.graph
    names = {n.id: _comment(n.name, 60) for n in g.nodes}
    out: list[str] = [
        _triple(f"「{_comment(spec.bot.display_name or spec.bot.name, 60)}」流程图"
                f"（{len(g.nodes)} 个节点，{len(g.edges)} 条边）。"
                "\n\n决策边：按业务条件分流（安全表达式，求值失败即中断）；结果边：按接口结果分叉；顺序边：无条件。\n"),
        "from langgraph.graph import END, START, StateGraph",
        "",
        "from .deps import AgentDeps",
        *[f"from .nodes import {n.id} as {_node_alias(n.id)}" for n in g.nodes],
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
        out.append(f"    graph.add_node({n.id!r}, {_node_alias(n.id)}.build(deps))"
                   f"  # {n.execution_type.value}: {names[n.id]}")
    out += ["", "    graph.add_edge(START, ENTRY_NODE)", "", "    # ---- 边 ----"]

    for n in g.nodes:
        edges = g.out_edges(n.id)
        if not edges:
            out.append(f"    graph.add_edge({n.id!r}, END)  # 「{names[n.id]}」为终点")
            continue
        kinds = {e.kind for e in edges}
        if kinds == {EdgeKind.sequence}:
            e = edges[0]
            out.append(f"    graph.add_edge({n.id!r}, {e.target!r})  # 顺序边：{names[n.id]} → {names[e.target]}")
            continue
        if EdgeKind.outcome in kinds or n.execution_type is ExecutionType.api:
            mapping: dict[str, str] = {}
            for e in edges:
                mapping[e.outcome or "success"] = e.target  # validate_spec 已保证 outcome 不重复
            dests = list(dict.fromkeys(mapping.values()))
            if "success" not in mapping or "error" not in mapping:
                dests.append("__end__")
            out += [
                f"    # 结果边：{names[n.id]}（" + "，".join(f"{k}→{names[v]}" for k, v in mapping.items()) + "）",
                "    graph.add_conditional_edges(",
                f"        {n.id!r},",
                f"        make_outcome_router({n.id!r}, {_py(mapping, 8)}, fallback=None, deps=deps),",
                f"        [{', '.join('END' if d == '__end__' else repr(d) for d in dests)}],",
                "    )",
            ]
            continue
        branches = [e for e in edges if e.kind is EdgeKind.decision and not e.is_default]
        default = next((e for e in edges if e.kind is EdgeKind.decision and e.is_default), None)
        dests = list(dict.fromkeys([*(e.target for e in branches), *([default.target] if default else [])]))
        if default is None:
            dests.append("__end__")
        out += [
            f"    # 决策边：{names[n.id]}",
            "    graph.add_conditional_edges(",
            f"        {n.id!r},",
            "        make_decision_router(",
            f"            {n.id!r},",
            "            [",
        ]
        for e in branches:
            out.append(f"                ({e.id!r}, {e.condition!r}, {e.target!r}),"
                       f"  # {_comment(e.label or '', 40)} → {names[e.target]}")
        out += [
            "            ],",
            f"            default={repr(default.target) if default else 'None'},"
            + (f"  # {_comment(default.label or '兜底', 40)} → {names[default.target]}" if default else ""),
            "            deps=deps,",
            "        ),",
            f"        [{', '.join('END' if d == '__end__' else repr(d) for d in dests)}],",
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


def test_agent_package_passes_import_whitelist():
    """与平台 CI 门禁同一套规则（tests/_import_guard.py）：标准库 + 核心白名单 + 相对导入，零私有 / 动态导入。"""
    from ._import_guard import check_package, format_violations

    violations = check_package(ROOT)
    assert not violations, format_violations(violations)
'''


def _render_readme(spec: AgentSpec, spec_hash: str) -> str:
    def cell(text: Any) -> str:
        return _comment(text, 80).replace("|", "\\|").replace("`", "'")

    rows = "\n".join(f"| `{n.id}` | {n.execution_type.value} | {cell(n.name)} | {cell(n.source.step_key or '-')} |"
                     for n in spec.graph.nodes)
    refs = ", ".join(f"`{c.secret_ref}`" for c in spec.capabilities if c.secret_ref) or "无"
    return f"""# {_comment(spec.bot.display_name or spec.bot.name)}

由 agentgenerator {__version__} 根据 `spec.yaml`（revision {spec.revision}，内容哈希 `{spec_hash[:12]}`）生成。

- `agent/` 可直接拷走嵌入任何 LangGraph 工程，只依赖 `langgraph`、`httpx`（Agent 节点另需注入一个 LangChain ChatModel）。
- 定制逻辑请放在 `agent/custom/`（重新生成不会覆盖）；其余文件受哈希保护，手改后重新生成会被拒绝。
- 凭证引用：{refs}（通过 `AgentDeps.secrets` 注入，切换环境地址用 `AgentDeps.endpoints`）。
- 场景回归：把 `scenarios.yaml`（v1）放到 `tests/` 下，`pytest tests/test_scenarios.py` 即按场景回放（`httpx.MockTransport`
  + 脚本化 LLM + 可选固定业务时钟 `business_now`）；`tests/scenarios.yaml` 不受哈希保护、不进 `SPEC_HASH`，重新生成时保留。

| Spec 节点 | 类型 | 名称 | 上游 step_key |
| --- | --- | --- | --- |
{rows}
"""


SCENARIO_RUNNER = '''"""scenarios.yaml v1 参数化回归执行器（固定模板；只依赖 pytest / httpx / pyyaml / langgraph 与本地 agent 包）。"""
import json
import pathlib
import sys

import httpx
import pytest
import yaml
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from agent import SECRET_REFS, AgentDeps, build_graph  # noqa: E402

FILE = pathlib.Path(__file__).with_name("scenarios.yaml")
DOC = (yaml.safe_load(FILE.read_text(encoding="utf-8")) if FILE.exists() else None) or {}
CASES = DOC.get("scenarios") or []


class ScriptedLLM:  # 按顺序回放 llm_responses（字符串原样返回，对象序列化为 JSON）
    def __init__(self, replies):
        self.replies = list(replies)

    def invoke(self, messages):
        assert self.replies, "llm_responses 不足"
        reply = self.replies.pop(0)
        text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
        return type("Msg", (), {"content": text})()


def _transport(mocks, unmatched):
    def handler(request):
        for m in mocks:
            query = {k: str(v) for k, v in (m.get("query") or {}).items()}
            if (m.get("method", "GET").upper(), m["path"]) == (request.method, request.url.path) \\
                    and all(request.url.params.get(k) == v for k, v in query.items()):
                return httpx.Response(m.get("status", 200), json=m.get("json"))
        unmatched.append(f"{request.method} {request.url.path}")
        return httpx.Response(501, json={"detail": "no http_mock matched"})
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("case", CASES, ids=[str(c.get("id")) for c in CASES])
def test_scenario(case):
    events, unmatched, expect = [], [], case.get("expect") or {}
    clock = {k: case.get(k, DOC.get(k)) for k in ("business_now", "business_tz")}
    deps = AgentDeps(llm=ScriptedLLM(case.get("llm_responses") or []), checkpointer=MemorySaver(), tracer=events.append,
                     http_client=httpx.Client(transport=_transport(case.get("http_mocks") or [], unmatched)),
                     secrets={ref: "scenario-token" for ref in SECRET_REFS}, **clock)
    app = build_graph(deps).compile(checkpointer=deps.checkpointer)
    cfg, status, error, detail, request = {"configurable": {"thread_id": str(case["id"])}}, "completed", None, "", None
    try:
        out = app.invoke({**(case.get("inputs") or {}), "user_input": case.get("user_input", "")}, cfg)
        if "__interrupt__" in out:
            request = out["__interrupt__"][0].value
            if "resume" in case:  # 默认自动填入中断返回的 payload_hash；显式给出时原样使用（篡改测试）
                out = app.invoke(Command(resume={"payload_hash": request["payload_hash"], **case["resume"]}), cfg)
        status = "interrupted" if "__interrupt__" in out else "completed"
    except Exception as exc:  # noqa: BLE001 - 期望的运行错误（如 RuleEvaluationError）在 expect 中断言
        status, error, detail = "error", type(exc).__name__, str(exc)
    state = app.get_state(cfg).values
    visited = [e["node"] for e in events if e["event"] == "node_exit"]
    entered = {e["node"] for e in events if e["event"] == "node_enter"}
    calls = [e["operation_id"] for e in events if e["event"] == "api_call"]
    assert not unmatched, f"未声明 http_mocks 的请求: {unmatched}"
    assert status == expect.get("status", "completed"), (status, error, detail)
    assert error == expect.get("error_type", error)
    assert request is None or expect.get("interrupt_node", request["node_id"]) == request["node_id"]
    for key, value in (expect.get("state") or {}).items():
        assert state.get(key) == value, (key, state.get(key))
    assert visited == expect.get("visited_nodes", visited)
    assert not entered & set(expect.get("forbidden_nodes") or []), entered
    assert calls == expect.get("api_calls", calls)
    assert not set(calls) & set(expect.get("forbidden_api_calls") or []), calls
    for text in expect.get("reply_contains") or []:
        assert text in (state.get("reply") or ""), (text, state.get("reply"))
'''


CUSTOM_INIT = '''"""受保护的开发者扩展区：重新生成时不会覆盖本目录下的任何文件。

可选钩子（定义后 graph.py 会自动调用）::

    def extend_graph(graph, deps):
        # 例如追加节点、包装已有节点、挂接自定义工具
        ...
"""
'''


def render_package(spec: AgentSpec, *, allow_write_methods: bool = False) -> dict[str, str]:
    """返回 {相对路径: 文件内容}（不含受保护的 custom/ 初始文件）。"""
    spec_hash = spec.content_hash()
    header = HEADER.format(version=__version__, short=spec_hash[:12])
    files: dict[str, str] = {
        "agent/__init__.py": _render_init(spec, spec_hash),
        "agent/deps.py": _render_deps(spec, allow_write_methods),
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
    files["tests/test_scenarios.py"] = header + SCENARIO_RUNNER
    files["tests/_import_guard.py"] = (
        "# vendored from agentgenerator compiler/import_guard.py（零私有依赖，请勿手改）\n"
        + IMPORT_GUARD_SRC.read_text(encoding="utf-8"))
    files["spec.yaml"] = f"# 生成这份代码的 Spec 快照（revision {spec.revision}）\n" + spec.to_yaml()
    files["README.md"] = _render_readme(spec, spec_hash)
    for path, content in files.items():
        _check_rel_path(path)
        if path.endswith(".py"):
            try:
                ast.parse(content)
            except SyntaxError as exc:  # pragma: no cover - 生成器缺陷保护
                raise RuntimeError(f"生成的 {path} 存在语法错误: {exc}") from exc
    return files


class UnsafeOutputPathError(ValueError):
    """生成 / 删除的文件路径解析后不在目标目录内（路径穿越）。"""


def _check_rel_path(rel: str) -> None:
    parts = Path(rel).parts
    if (not rel or Path(rel).is_absolute() or ".." in parts or "\\" in rel
            or any(not part or part.startswith("~") for part in parts)):
        raise UnsafeOutputPathError(f"不安全的相对路径: {rel!r}")


def _inside(base: Path, rel: str) -> Path:
    """返回 base/rel 的绝对路径，并确认它解析后（含符号链接）仍位于 base 内。"""
    _check_rel_path(rel)
    base_resolved = base.resolve()
    target = (base_resolved / rel).resolve()
    if target != base_resolved and base_resolved not in target.parents:
        raise UnsafeOutputPathError(f"路径 {rel!r} 解析后位于目标目录之外: {target}")
    return target


_COMPILE_LOCKS: dict[str, threading.Lock] = {}
_COMPILE_LOCKS_GUARD = threading.Lock()


def _compile_lock(link: Path) -> threading.Lock:
    with _COMPILE_LOCKS_GUARD:
        return _COMPILE_LOCKS.setdefault(str(link), threading.Lock())


def _managed_changes(out: Path, old_files: dict[str, str]) -> list[str]:
    modified: list[str] = []
    for rel, digest in sorted(old_files.items()):
        try:
            path = _inside(out, rel)
        except UnsafeOutputPathError:
            modified.append(f"{rel} (清单路径不安全)")
            continue
        if not path.exists():
            modified.append(f"{rel} (已删除)")
        elif _sha(path.read_bytes()) != digest:
            modified.append(rel)
    return modified


def _publish_link(root: Path, bot_name: str) -> Path:
    """``<root>/<bot>`` 发布指针（逻辑路径，不解析）。已存在时必须是指向本 Bot 构建目录的符号链接或旧式真实目录。"""
    root_r = root.resolve()
    link = root_r / bot_name
    _check_rel_path(bot_name)
    if link.is_symlink():
        target = link.resolve()
        builds = (root_r / BUILDS_DIR / bot_name).resolve()
        if builds not in target.parents:
            raise UnsafeOutputPathError(f"{link} 是指向构建目录之外的符号链接: {target}")
    elif link.exists() and not link.is_dir():
        raise UnsafeOutputPathError(f"{link} 已存在且不是目录")
    return link


def _switch_pointer(link: Path, build_dir: Path) -> None:
    """原子切换发布指针：新建临时符号链接 → os.replace 覆盖旧链接（读者要么看到旧构建，要么看到新构建）。

    旧版本遗留的真实目录（非符号链接）会一次性迁移为构建目录（仅这一次迁移存在极短的切换窗口）。
    """
    tmp = link.parent / f".{link.name}.link-{uuid.uuid4().hex[:8]}"
    os.symlink(os.path.relpath(build_dir, link.parent), tmp, target_is_directory=True)
    try:
        if link.exists() and not link.is_symlink():
            os.replace(link, build_dir.parent / f"legacy-{uuid.uuid4().hex[:8]}")
        os.replace(tmp, link)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _gc_builds(builds: Path, keep: set[Path]) -> None:
    """回收旧构建：保留最近 KEEP_BUILDS 个、当前 / 上一个构建，以及替换后未满宽限期的构建。"""
    now = time.time()
    entries = sorted((p for p in builds.iterdir() if p.is_dir() and not p.is_symlink()),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    for index, path in enumerate(entries):
        hidden_staging = path.name.startswith(".")
        if path in keep or (index < KEEP_BUILDS and not hidden_staging):
            continue
        if now - path.stat().st_mtime > BUILD_GC_GRACE_S:
            shutil.rmtree(path, ignore_errors=True)


def compile_spec(spec: AgentSpec, output_root: str | Path = "generated", *, force: bool = False,
                 allow_write_methods: bool = False, allowed_hosts: Any = None,
                 before_publish: Callable[[CompileResult], None] | None = None) -> CompileResult:
    """编译 Spec 到 ``<output_root>/<bot_name>/``（对外路径不变，内部是指向不可变构建目录的符号链接）。

    - 受管文件被手改时拒绝覆盖（除非 ``force=True``）；``agent/custom/`` 与其他非受管文件始终带入新构建；
    - 在 ``<output_root>/.builds/<bot>/`` 下完整渲染、校验并写好新构建，再原子切换指针：
      并发读者永远看不到目录消失或写了一半的产物；失败时指针保持原样；
    - 任何文件路径解析后都必须位于目标目录内（防路径穿越）。
    """
    diagnostics = validate_spec(spec, allow_write_methods=allow_write_methods, allowed_hosts=allowed_hosts)
    if any(d.level == "error" for d in diagnostics):
        raise SpecValidationError(diagnostics)

    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    link = _publish_link(root, spec.bot.name)
    files = render_package(spec, allow_write_methods=allow_write_methods)  # 先在内存里渲染 + 语法校验

    with _compile_lock(link):
        current = link.resolve() if link.exists() else None
        manifest_path = link / MANIFEST_NAME
        old_files: dict[str, str] = {}
        modified: list[str] = []
        if manifest_path.exists():
            old_files = json.loads(manifest_path.read_text(encoding="utf-8")).get("files", {})
            modified = _managed_changes(link, old_files)
        elif (link / "agent").exists():
            modified = ["agent/ (目录已存在但没有受管清单)"]
        if modified and not force:
            raise ManagedFilesModifiedError(modified, link)

        result = CompileResult(bot_name=spec.bot.name, output_dir=link, agent_dir=link / "agent",
                               spec_hash=spec.content_hash(), forced_overwrites=modified if force else [])
        builds = link.parent / BUILDS_DIR / spec.bot.name
        builds.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=builds))
        build_dir: Path | None = None
        try:
            if current is not None:  # 带入非受管文件（custom/、开发者自建的测试等），去掉旧的受管文件
                shutil.copytree(current, staging, dirs_exist_ok=True, symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__"))
                for rel in sorted(old_files):
                    try:
                        stale = _inside(staging, rel)
                    except UnsafeOutputPathError:
                        continue
                    if rel.startswith(PROTECTED_PREFIX) or not stale.is_file():
                        continue
                    stale.unlink()
                    if rel not in files:
                        result.removed_stale.append(rel)
            for rel, content in files.items():
                path = _inside(staging, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                result.written.append(rel)
            custom = _inside(staging, "agent/custom/__init__.py")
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
            (staging / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            build_dir = builds / f"{time.strftime('%Y%m%dT%H%M%S')}-{result.spec_hash[:8]}-{uuid.uuid4().hex[:6]}"
            os.replace(staging, build_dir)          # 构建目录就位（此后不可变，但对读者尚不可见）
            result.build_dir = build_dir
            if before_publish is not None:          # 单一提交点：先让调用方落盘版本库，失败则直接清理未发布目录
                before_publish(result)
            _switch_pointer(link, build_dir)        # 原子切换发布指针：读者只会看到版本已落盘的完整构建
        except BaseException:
            if build_dir is not None and build_dir.exists() and (not link.exists() or link.resolve() != build_dir.resolve()):
                shutil.rmtree(build_dir, ignore_errors=True)
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        previous = current
        if previous is not None and previous.parent != builds.resolve():  # 旧式真实目录已迁移进 builds/
            previous = next((p for p in builds.iterdir() if p.name.startswith("legacy-")), None)
        result.build_dir, result.previous_build = build_dir, previous
        _gc_builds(builds, keep={p for p in (build_dir, previous) if p is not None})
    return result


def rollback_publish(result: CompileResult) -> None:
    """撤销一次发布（两阶段提交的回滚分支）：指针原子切回发布前的构建（首次发布则移除指针），再删除本次构建。"""
    link = result.output_dir
    with _compile_lock(link):
        if result.previous_build is not None and result.previous_build.exists():
            _switch_pointer(link, result.previous_build)
        elif link.is_symlink():
            link.unlink()
        if result.build_dir is not None:
            shutil.rmtree(result.build_dir, ignore_errors=True)
