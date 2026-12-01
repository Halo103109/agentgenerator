"""声明式 Agent Spec（施工图纸）：唯一事实来源，可 YAML/JSON 双向序列化，可放心进 Git（凭证只存 secret_ref）。"""
from __future__ import annotations

import hashlib
import json
import keyword
import re
from typing import Any, ClassVar, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from agentgenerator.netpolicy import HTTP_METHODS, READ_ONLY_METHODS, host_of

from .diagnostics import Diagnostic
from .ir import EdgeKind, ExecutionType

SPEC_FORMAT_VERSION = "1.1"
# 可加载的 Spec 格式版本。1.0 → 1.1：规则赋值新增 nullable / on_error（缺省即 Fail-Closed 的 halt），
# 1.0 Spec 无需改写即可加载，并按 1.1 的默认语义运行（规则求值异常一律中断，不再静默置空）。
SUPPORTED_SPEC_VERSIONS = ("1.0", "1.1")
RuleErrorPolicy = Literal["halt", "set_null"]

FieldType = Literal["str", "int", "float", "bool", "date", "dict", "list", "any"]

# 生成包内置的系统字段（不需要在 state_fields 声明）
SYSTEM_FIELDS: dict[str, dict[str, Any]] = {
    "user_input": {"type": "str", "description": "用户本轮输入"},
    "api_outcomes": {"type": "dict", "description": "接口节点结果分类 {node_id: outcome}（结果边路由依据）"},
    "errors": {"type": "list", "description": "运行期非致命错误（规则求值、字段校正、接口异常等）"},
}
AGENT_FORBIDDEN_WRITES = set(SYSTEM_FIELDS)  # 任何节点都不允许写系统字段（只由运行时维护）
API_OUTCOMES = ("success", "not_found", "auth_error", "client_error", "error")

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_LIKE = re.compile(r"(\bsk-[A-Za-z0-9_\-]{6,}|Bearer\s+\S{6,})")
_OPERATION_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,127}$")
_SECRET_REF = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# 参数名允许 OpenAPI 常见的 ``X-Request-Id`` / ``page[size]``（生成代码时映射成安全标识符），
# 但禁止会破坏路径模板或 URL 结构的字符与空白 / 控制字符。
_PARAM_FORBIDDEN_CHARS = set('{}/\\?#%&="\'`')


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BotProfile(_Strict):
    name: str = Field(description="Python 包安全的 Bot 标识（生成目录名）")
    display_name: str = ""
    profile: str = ""
    boundaries: list[str] = Field(default_factory=list)


class SourceSnapshot(_Strict):
    workflow_id: str | None = None
    workflow_name: str | None = None
    canvas_revision: int | None = None
    source_hash: str | None = None
    ir_version: str | None = None
    import_errors: list[str] = Field(default_factory=list)
    """上游导入阶段的 error 级诊断（如悬空边被丢弃）。非空即阻断编译：必须修正上游后重新导入。"""


class StateField(_Strict):
    name: str
    type: FieldType = "any"
    description: str = ""
    enum: list[Any] | None = None
    ontology_ref: str | None = None


class NodeSource(_Strict):
    """上游出处（用于画布还原与追溯）。"""
    node_id: str | None = None
    step_key: str | None = None
    raw_label: str | None = None
    business_type: str | None = None
    kind: str | None = None
    role: str | None = None
    ontology_status: str | None = None
    x: float | None = None
    y: float | None = None
    color: str | None = None
    class_id: str | None = None        # 上游 properties.classId（本体类，M2 接 OntologyProvider 校验）
    class_label: str | None = None     # 上游 properties.classLabel


class _OmitDefaults(_Strict):
    """序列化时省略取缺省值的语义开关，保持 1.0 风格的简洁 YAML 与稳定的内容哈希。"""
    _omit_if: ClassVar[dict[str, Any]] = {}

    @model_serializer(mode="wrap")
    def _drop_defaults(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for key, default in self._omit_if.items():
            if key in data and data[key] == default:
                data.pop(key)
        return data


class Assignment(_OmitDefaults):
    """规则赋值。四态语义：ok / null_allowed / missing_input / eval_error。

    - ``nullable``：结果为 None 时是否合法（True → ``null_allowed``；False → 视为 ``missing_input``）；
    - ``on_error``：``missing_input`` / ``eval_error`` 时的处理；None 表示继承所在 RuleConfig 的 ``on_error``。
    """
    _omit_if: ClassVar[dict[str, Any]] = {"nullable": False}

    field: str
    expr: str
    nullable: bool = False
    on_error: RuleErrorPolicy | None = None


class RuleConfig(_OmitDefaults):
    """``on_error``：节点级缺省策略。``halt``（默认，Fail-Closed：中断运行）/ ``set_null``（写 None 并记录 errors）。"""
    _omit_if: ClassVar[dict[str, Any]] = {"on_error": "halt"}

    assignments: list[Assignment] = Field(default_factory=list)
    description: str = ""
    on_error: RuleErrorPolicy = "halt"

    def effective_on_error(self, assignment: Assignment) -> str:
        return assignment.on_error or self.on_error


class ApiConfig(_Strict):
    capability: str
    operation_id: str
    path_params: dict[str, str] = Field(default_factory=dict)   # 参数名 -> 安全表达式
    query_params: dict[str, str] = Field(default_factory=dict)
    result_field: str | None = None
    timeout_s: float = Field(default=10.0, gt=0, le=300)


class AgentConfig(_Strict):
    instruction: str
    reads: list[str] = Field(default_factory=list)
    writes: list[str] = Field(default_factory=list)
    max_attempts: int = Field(default=2, ge=1, le=5)


class HumanConfig(_Strict):
    title: str
    show_fields: list[str] = Field(default_factory=list)
    decision_field: str = "human_approved"


class SpecNode(_Strict):
    id: str
    name: str
    execution_type: ExecutionType
    source: NodeSource = Field(default_factory=NodeSource)
    needs_review: bool = False
    rule: RuleConfig | None = None
    api: ApiConfig | None = None
    agent: AgentConfig | None = None
    human: HumanConfig | None = None


class SpecEdge(_Strict):
    id: str
    source: str
    target: str
    kind: EdgeKind
    condition: str | None = None        # 决策边条件（安全表达式）
    is_default: bool = False            # 决策边兜底
    outcome: str | None = None          # 结果边对应的接口结果
    label: str | None = None
    source_edge_id: str | None = None


class GraphSpec(_Strict):
    entry: str
    nodes: list[SpecNode]
    edges: list[SpecEdge] = Field(default_factory=list)

    def node(self, node_id: str) -> SpecNode:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(node_id)

    def out_edges(self, node_id: str) -> list[SpecEdge]:
        return [e for e in self.edges if e.source == node_id]


class CapabilityOperation(_Strict):
    operation_id: str
    method: str
    path: str
    summary: str = ""
    path_params: list[str] = Field(default_factory=list)
    query_params: list[str] = Field(default_factory=list)


class Capability(_Strict):
    """外部能力绑定（M1 仅 OpenAPI）。只允许 secret_ref，不允许任何明文凭证字段。"""
    id: str
    kind: Literal["openapi"] = "openapi"
    title: str = ""
    base_url: str = ""
    openapi_url: str | None = None
    auth: Literal["none", "bearer"] = "none"
    secret_ref: str | None = None
    operations: list[CapabilityOperation] = Field(default_factory=list)

    def operation(self, operation_id: str) -> CapabilityOperation | None:
        return next((o for o in self.operations if o.operation_id == operation_id), None)


class AgentSpec(_Strict):
    spec_version: str = SPEC_FORMAT_VERSION
    revision: int = 0
    bot: BotProfile
    source_snapshot: SourceSnapshot = Field(default_factory=SourceSnapshot)
    state_fields: list[StateField] = Field(default_factory=list)
    graph: GraphSpec
    capabilities: list[Capability] = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_plaintext_secret(self) -> "AgentSpec":
        for cap in self.capabilities:
            for value in (cap.base_url, cap.openapi_url or "", cap.secret_ref or ""):
                if _SECRET_LIKE.search(value):
                    raise ValueError(f"能力 {cap.id} 疑似包含明文凭证；Spec 只能存 secret_ref")
        return self

    # ---- 序列化 ---------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), allow_unicode=True, sort_keys=False, width=120)

    @classmethod
    def from_yaml(cls, text: str) -> "AgentSpec":
        return cls.model_validate(yaml.safe_load(text))

    @classmethod
    def from_json(cls, text: str) -> "AgentSpec":
        return cls.model_validate_json(text)

    def content_hash(self) -> str:
        """内容哈希（不含 revision，用于判断两版是否实质相同）。"""
        data = self.to_dict()
        data.pop("revision", None)
        canonical = json.dumps(data, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # ---- 便捷访问 -------------------------------------------------------
    def capability(self, cap_id: str) -> Capability | None:
        return next((c for c in self.capabilities if c.id == cap_id), None)

    def field(self, name: str) -> StateField | None:
        return next((f for f in self.state_fields if f.name == name), None)


def is_identifier(name: str) -> bool:
    """ASCII 标识符（用于 Bot 名、节点 ID：会成为模块名）。"""
    return isinstance(name, str) and bool(_IDENT.match(name)) and not keyword.iskeyword(name)


def is_module_name(name: str) -> bool:
    """可安全作为生成包内模块 / 文件名的标识符：ASCII 标识符且不以下划线开头（防止覆盖 ``__init__`` 等）。"""
    return is_identifier(name) and not name.startswith("_")


def is_field_name(name: str) -> bool:
    """State 字段名：允许中文等 Unicode 标识符（如上游“水位”）。"""
    return isinstance(name, str) and name.isidentifier() and not keyword.iskeyword(name) and not name.startswith("_")


def is_operation_id(value: str) -> bool:
    return isinstance(value, str) and bool(_OPERATION_ID.match(value))


def is_param_name(name: str) -> bool:
    """OpenAPI 参数名是否可安全使用（可以不是 Python 标识符，生成代码时会做安全映射）。"""
    return (isinstance(name, str) and 0 < len(name) <= 128 and name.isprintable()
            and not any(ch.isspace() or ch in _PARAM_FORBIDDEN_CHARS for ch in name))


def reachable_nodes(graph: GraphSpec) -> set[str]:
    """从入口出发沿出边可达的节点集合。"""
    adjacency: dict[str, list[str]] = {}
    for e in graph.edges:
        adjacency.setdefault(e.source, []).append(e.target)
    ids = {n.id for n in graph.nodes}
    if graph.entry not in ids:
        return set()
    seen, stack = {graph.entry}, [graph.entry]
    while stack:
        for nxt in adjacency.get(stack.pop(), []):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def validate_spec(spec: AgentSpec, *, allow_write_methods: bool = False,
                  allowed_hosts: Any = None) -> list[Diagnostic]:
    """编译前的确定性校验。error 级别会阻止编译。

    - ``allow_write_methods``：M1/M2 默认 False，接口节点只能绑定只读方法（GET / HEAD）；M3 写操作再开启。
    - ``allowed_hosts``：平台出站主机白名单（None 表示不校验，例如离线单元测试 / 剥离工程）。
    """
    from agentgenerator.compiler.runtime_lib.expr import ExprError, referenced_names  # 避免循环导入

    diags: list[Diagnostic] = []

    def err(code: str, msg: str, node: str | None = None, edge: str | None = None, level: str = "error") -> None:
        diags.append(Diagnostic(level=level, code=code, message=msg, node_id=node, edge_id=edge))  # type: ignore[arg-type]

    if spec.spec_version not in SUPPORTED_SPEC_VERSIONS:
        err("spec_version_unsupported",
            f"不支持的 spec_version {spec.spec_version!r}（支持 {list(SUPPORTED_SPEC_VERSIONS)}）")
    if not is_identifier(spec.bot.name):
        err("bot_name_invalid", f"bot.name 必须是合法 Python 标识符: {spec.bot.name!r}")
    for item in spec.source_snapshot.import_errors:
        err("source_import_error", f"上游导入存在未解决的结构错误（需修正上游 JSON 后重新导入）: {item}")

    known_fields = {f.name for f in spec.state_fields} | set(SYSTEM_FIELDS)
    seen_fields: set[str] = set()
    for f in spec.state_fields:
        if not is_field_name(f.name):
            err("field_name_invalid", f"State 字段名不合法: {f.name!r}")
        if f.name in SYSTEM_FIELDS:
            err("field_reserved", f"State 字段与系统字段重名: {f.name}")
        if f.name in seen_fields:
            err("field_duplicate", f"State 字段重复声明: {f.name}")
        seen_fields.add(f.name)
        if f.enum is not None and not all(isinstance(v, (str, int, float, bool)) or v is None for v in f.enum):
            err("field_enum_invalid", f"字段 {f.name} 的枚举值只能是字符串 / 数字 / 布尔 / null")

    # ---- 能力（OpenAPI 绑定）：会成为生成包内的模块名、函数名与 URL ----------------
    cap_ids: set[str] = set()
    for cap in spec.capabilities:
        if not is_module_name(cap.id):
            err("capability_id_invalid", f"能力 ID 必须是不以下划线开头的 ASCII 标识符: {cap.id!r}")
        if cap.id in cap_ids:
            err("capability_id_duplicate", f"能力 ID 重复: {cap.id}")
        cap_ids.add(cap.id)
        if cap.secret_ref is not None and not _SECRET_REF.match(cap.secret_ref):
            err("secret_ref_invalid", f"能力 {cap.id} 的 secret_ref 必须是环境变量风格的名字: {cap.secret_ref!r}")
        if cap.auth == "bearer" and not cap.secret_ref:
            err("secret_ref_missing", f"能力 {cap.id} 使用 Bearer 鉴权但没有 secret_ref", level="warning")
        for label, url in (("base_url", cap.base_url), ("openapi_url", cap.openapi_url)):
            if not url:
                continue
            host = host_of(url)
            if host is None:
                err("capability_url_invalid", f"能力 {cap.id} 的 {label} 必须是 http(s) 绝对地址: {url!r}")
            elif allowed_hosts is not None and host not in allowed_hosts:
                err("capability_host_not_allowed",
                    f"能力 {cap.id} 的 {label} 主机 {host!r} 不在出站白名单 {sorted(allowed_hosts)} 内")
        op_ids: set[str] = set()
        for op in cap.operations:
            if not is_operation_id(op.operation_id):
                err("operation_id_invalid", f"能力 {cap.id} 的 operationId 不合法: {op.operation_id!r}")
            if op.operation_id in op_ids:
                err("operation_id_duplicate", f"能力 {cap.id} 中 operationId 重复: {op.operation_id}")
            op_ids.add(op.operation_id)
            if op.method.upper() not in HTTP_METHODS:
                err("operation_method_invalid", f"操作 {op.operation_id} 的 HTTP 方法不合法: {op.method!r}")
            if not op.path.startswith("/") or "://" in op.path or not op.path.isprintable():
                err("operation_path_invalid", f"操作 {op.operation_id} 的路径必须以 / 开头的相对路径: {op.path!r}")
            params = [*op.path_params, *op.query_params]
            for name in params:
                if not is_param_name(name):
                    err("param_name_invalid", f"操作 {op.operation_id} 的参数名不合法: {name!r}")
            if len(params) != len(set(params)):
                err("param_name_duplicate", f"操作 {op.operation_id} 的参数名重复: {params}")
            for name in op.path_params:
                if "{" + name + "}" not in op.path:
                    err("path_param_not_in_path", f"操作 {op.operation_id} 的路径参数 {name!r} 不在路径模板中")

    def check_expr(expr: str, node: str | None = None, edge: str | None = None) -> None:
        try:
            names = referenced_names(expr)
        except ExprError as exc:
            err("expr_invalid", f"表达式不合法 `{expr}`: {exc}", node, edge)
            return
        unknown = sorted(names - known_fields)
        if unknown:
            err("expr_unknown_field", f"表达式 `{expr}` 引用了未声明字段: {unknown}", node, edge)

    def check_field(name: str, node: str, what: str) -> None:
        if name not in known_fields:
            err("field_undeclared", f"{what} 引用了未声明字段: {name}", node)

    def check_write(name: str, node: str, code: str, what: str) -> None:
        check_field(name, node, what)
        if name in SYSTEM_FIELDS:
            err(code, f"{what}不允许写系统字段: {name}", node)

    node_ids = [n.id for n in spec.graph.nodes]
    if len(node_ids) != len(set(node_ids)):
        err("node_id_duplicate", "Spec 节点 ID 重复")
    ids = set(node_ids)
    if spec.graph.entry not in ids:
        err("entry_missing", f"入口节点不存在: {spec.graph.entry}")

    for node in spec.graph.nodes:
        if not is_module_name(node.id):
            err("node_id_invalid", f"节点 ID 必须是不以下划线开头的 ASCII 标识符: {node.id!r}", node.id)
        et = node.execution_type
        config = getattr(node, et.value)
        if config is None:
            err("node_config_missing", f"{et.value} 节点缺少配置", node.id)
        elif et is ExecutionType.rule:
            for a in node.rule.assignments:  # type: ignore[union-attr]
                check_write(a.field, node.id, "rule_write_forbidden", "规则赋值")
                check_expr(a.expr, node.id)
        elif et is ExecutionType.api:
            api = node.api
            cap = spec.capability(api.capability)  # type: ignore[union-attr]
            if cap is None:
                err("capability_missing", f"未定义能力: {api.capability}", node.id)  # type: ignore[union-attr]
            else:
                op = cap.operation(api.operation_id)  # type: ignore[union-attr]
                if op is None:
                    err("operation_missing", f"能力 {cap.id} 中找不到操作 {api.operation_id}", node.id)  # type: ignore[union-attr]
                else:
                    missing = sorted(set(op.path_params) - set(api.path_params))  # type: ignore[union-attr]
                    if missing:
                        err("path_param_unmapped", f"路径参数未映射: {missing}", node.id)
                    unknown = sorted((set(api.path_params) - set(op.path_params))  # type: ignore[union-attr]
                                     | (set(api.query_params) - set(op.query_params)))  # type: ignore[union-attr]
                    if unknown:
                        err("param_unknown", f"接口 {op.operation_id} 没有这些参数: {unknown}", node.id)
                    if not allow_write_methods and op.method.upper() not in READ_ONLY_METHODS:
                        err("api_method_not_allowed",
                            f"当前阶段只允许只读接口（GET / HEAD），{op.operation_id} 为 {op.method.upper()}"
                            "（写操作需在 M3 显式开启 allow_write_methods）", node.id)
            for expr in [*api.path_params.values(), *api.query_params.values()]:  # type: ignore[union-attr]
                check_expr(expr, node.id)
            if api.result_field:  # type: ignore[union-attr]
                check_write(api.result_field, node.id, "api_result_field_forbidden", "接口结果字段")  # type: ignore[union-attr]
        elif et is ExecutionType.agent:
            for name in node.agent.reads:  # type: ignore[union-attr]
                check_field(name, node.id, "Agent 读取")
            for name in node.agent.writes:  # type: ignore[union-attr]
                check_write(name, node.id, "agent_write_forbidden", "Agent 节点")
        elif et is ExecutionType.human:
            for name in node.human.show_fields:  # type: ignore[union-attr]
                check_field(name, node.id, "人工确认展示")
            check_write(node.human.decision_field, node.id, "human_decision_field_forbidden",  # type: ignore[union-attr]
                        "人工确认结果字段")

        outs = spec.graph.out_edges(node.id)
        kinds = {e.kind for e in outs}
        if et is ExecutionType.api:
            if EdgeKind.decision in kinds:
                err("api_decision_edge", "接口节点只能有结果边（成功/查无/报错）；业务条件请放到其后的规则节点", node.id)
            seen_outcomes: set[str] = set()
            for e in outs:
                if e.kind is not EdgeKind.outcome:
                    continue
                if e.outcome not in API_OUTCOMES:
                    err("outcome_invalid", f"结果边 outcome 不合法: {e.outcome!r}", node.id, e.id)
                elif e.outcome in seen_outcomes:
                    err("outcome_duplicate", f"接口节点存在重复的 {e.outcome} 结果边", node.id, e.id)
                seen_outcomes.add(e.outcome or "")
        else:
            if EdgeKind.outcome in kinds:
                err("outcome_edge_on_non_api", "只有接口节点可以有结果边", node.id)
        if EdgeKind.sequence in kinds and len(outs) > 1:
            err("sequence_ambiguous", "存在多条出边时不能使用无条件顺序边", node.id)
        defaults = [e for e in outs if e.kind is EdgeKind.decision and e.is_default]
        if len(defaults) > 1:
            err("decision_default_multiple", "决策边只能有一条兜底边", node.id)
        for e in outs:
            if e.kind is EdgeKind.decision and not e.is_default:
                if not e.condition:
                    err("decision_condition_missing", f"决策边缺少条件（上游标签: {e.label!r}）", node.id, e.id)
                else:
                    check_expr(e.condition, node.id, e.id)

    edge_ids = [e.id for e in spec.graph.edges]
    if len(edge_ids) != len(set(edge_ids)):
        err("edge_id_duplicate", "Spec 边 ID 重复")
    for e in spec.graph.edges:
        if e.source not in ids or e.target not in ids:
            err("edge_dangling", f"边端点不存在: {e.source} -> {e.target}", edge=e.id)

    if spec.graph.entry in ids:
        reached = reachable_nodes(spec.graph)
        for node in spec.graph.nodes:
            if node.id not in reached:
                err("node_unreachable", f"节点「{node.name}」从入口 {spec.graph.entry} 不可达", node.id)
    return diags
