"""仓储层：工作流快照、会话、开发待办、试调验证记录的存取（全部基于 :class:`WorkspaceDB`）。"""
from __future__ import annotations

import json
import secrets as _secrets
from typing import Any, Iterable

from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import WorkflowIR
from agentgenerator.models.spec import AgentSpec
from agentgenerator.models.workbench import (
    ChatMessage,
    CompiledInfo,
    DevTicket,
    FieldMeta,
    OpenAPISource,
    PrefillProposal,
    VerificationRecord,
    WorkbenchSession,
    utcnow,
)

from .db import WorkspaceDB

__all__ = [
    "WorkflowRepo",
    "SessionRepo",
    "TicketRepo",
    "VerificationRepo",
    "RevisionConflictError",
    "new_id",
]


def new_id(prefix: str) -> str:
    return f"{prefix}_{_secrets.token_hex(6)}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class RevisionConflictError(RuntimeError):
    """乐观锁冲突：会话已被其他请求更新（base_revision 过期）。"""

    def __init__(self, session_id: str, expected: int, actual: int | None):
        super().__init__(f"会话 {session_id} 版本冲突：提交基于 v{expected}，当前为 v{actual}")
        self.session_id, self.expected, self.actual = session_id, expected, actual


# ---------------------------------------------------------------------------
# 工作流导入快照 + 永久含错源哈希
# ---------------------------------------------------------------------------
class WorkflowRepo:
    def __init__(self, db: WorkspaceDB):
        self.db = db

    def save(self, key: str, ir: WorkflowIR) -> None:
        errors = [d for d in ir.diagnostics if d.level == "error"]
        now = utcnow()
        ir_json = ir.model_dump_json()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO workflows(workflow_id, name, ir_json, source_hash, import_errors, imported_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(workflow_id) DO UPDATE SET name = excluded.name, "
                "ir_json = excluded.ir_json, source_hash = excluded.source_hash, "
                "import_errors = excluded.import_errors, imported_at = excluded.imported_at",
                (key, ir.name, ir_json, ir.source_hash, _dumps([d.model_dump() for d in errors]), now))
            if ir.source_hash:
                conn.execute(
                    "INSERT OR IGNORE INTO workflow_snapshots(source_hash, workflow_id, name, ir_json, imported_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (ir.source_hash, key, ir.name, ir_json, now))
            if errors:
                conn.execute(
                    "INSERT OR REPLACE INTO tainted_sources(source_hash, diagnostics, recorded_at) VALUES (?, ?, ?)",
                    (ir.source_hash, _dumps([d.model_dump() for d in errors]), now))

    def get(self, key: str) -> WorkflowIR | None:
        row = self.db.query_one("SELECT ir_json FROM workflows WHERE workflow_id = ?", (key,))
        return WorkflowIR.model_validate_json(row["ir_json"]) if row else None

    def get_by_hash(self, source_hash: str) -> WorkflowIR | None:
        """按 source_hash 读取不可变工作流快照，避免同 workflow_id 覆盖导入污染历史会话。"""
        if not source_hash:
            return None
        row = self.db.query_one("SELECT ir_json FROM workflow_snapshots WHERE source_hash = ?", (source_hash,))
        if row is None:
            row = self.db.query_one("SELECT ir_json FROM workflows WHERE source_hash = ?", (source_hash,))
        return WorkflowIR.model_validate_json(row["ir_json"]) if row else None

    def list(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT workflow_id, name, source_hash, import_errors, imported_at FROM workflows "
                             "ORDER BY imported_at DESC")
        return [{"workflow_id": r["workflow_id"], "name": r["name"], "source_hash": r["source_hash"],
                 "import_errors": json.loads(r["import_errors"]), "imported_at": r["imported_at"]} for r in rows]

    def tainted(self, source_hash: str) -> list[Diagnostic]:
        if not source_hash:
            return []
        row = self.db.query_one("SELECT diagnostics FROM tainted_sources WHERE source_hash = ?", (source_hash,))
        return [Diagnostic.model_validate(d) for d in json.loads(row["diagnostics"])] if row else []

    def import_errors_for(self, workflow_id: str | None, source_hash: str | None) -> list[Diagnostic]:
        """当前快照中 workflow_id 或 source_hash 命中的工作流的 error 级诊断。"""
        rows = self.db.query("SELECT import_errors FROM workflows WHERE (? IS NOT NULL AND workflow_id = ?) "
                             "OR (? IS NOT NULL AND source_hash = ?)",
                             (workflow_id, workflow_id, source_hash, source_hash))
        return [Diagnostic.model_validate(d) for r in rows for d in json.loads(r["import_errors"])]


# ---------------------------------------------------------------------------
# 工作台会话
# ---------------------------------------------------------------------------
_SESSION_COLUMNS = ("session_id, workflow_id, title, sample, spec_json, revision, row_version, baseline_json, messages, "
                    "field_meta, history_assembly, openapi_url, openapi_json, prefill_json, layout_json, compiled_json, "
                    "created_at, updated_at")


class SessionRepo:
    def __init__(self, db: WorkspaceDB):
        self.db = db

    @staticmethod
    def _row_to_session(row: Any) -> WorkbenchSession:
        return WorkbenchSession(
            session_id=row["session_id"],
            workflow_id=row["workflow_id"],
            title=row["title"],
            sample=row["sample"],
            spec=AgentSpec.model_validate_json(row["spec_json"]),
            revision=row["revision"],
            row_version=row["row_version"],
            baseline_spec=AgentSpec.model_validate_json(row["baseline_json"]),
            messages=[ChatMessage.model_validate(m) for m in json.loads(row["messages"])],
            field_meta={k: FieldMeta.model_validate(v) for k, v in json.loads(row["field_meta"]).items()},
            history_assembly=json.loads(row["history_assembly"]) if row["history_assembly"] else None,
            openapi_url=row["openapi_url"],
            openapi={k: OpenAPISource.model_validate(v) for k, v in json.loads(row["openapi_json"]).items()},
            prefill=[PrefillProposal.model_validate(p) for p in json.loads(row["prefill_json"])],
            layout_overrides=json.loads(row["layout_json"]) if row["layout_json"] else {},
            compiled=CompiledInfo.model_validate_json(row["compiled_json"]) if row["compiled_json"] else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _values(s: WorkbenchSession) -> tuple[Any, ...]:
        return (
            s.session_id, s.workflow_id, s.title, s.sample, s.spec.model_dump_json(exclude_none=True), s.revision,
            s.row_version, s.baseline_spec.model_dump_json(exclude_none=True),
            _dumps([m.model_dump() for m in s.messages]),
            _dumps({k: v.model_dump() for k, v in s.field_meta.items()}),
            _dumps(s.history_assembly) if s.history_assembly is not None else None,
            s.openapi_url,
            _dumps({k: v.model_dump() for k, v in s.openapi.items()}),
            _dumps([p.model_dump() for p in s.prefill]),
            _dumps(s.layout_overrides),
            s.compiled.model_dump_json() if s.compiled else None,
            s.created_at, s.updated_at,
        )

    def create(self, session: WorkbenchSession) -> WorkbenchSession:
        placeholders = ", ".join("?" * 18)
        self.db.execute(f"INSERT INTO sessions({_SESSION_COLUMNS}) VALUES ({placeholders})", self._values(session))
        return session

    def get(self, session_id: str) -> WorkbenchSession | None:
        row = self.db.query_one(f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE session_id = ?", (session_id,))
        return self._row_to_session(row) if row else None

    def list(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT session_id, workflow_id, title, sample, revision, created_at, updated_at, "
                             "compiled_json FROM sessions ORDER BY updated_at DESC")
        out = []
        for r in rows:
            compiled = json.loads(r["compiled_json"]) if r["compiled_json"] else None
            out.append({"session_id": r["session_id"], "workflow_id": r["workflow_id"], "title": r["title"],
                        "sample": r["sample"], "revision": r["revision"], "created_at": r["created_at"],
                        "updated_at": r["updated_at"], "bot_name": compiled["bot_name"] if compiled else None})
        return out

    def all(self) -> list[WorkbenchSession]:
        rows = self.db.query(f"SELECT {_SESSION_COLUMNS} FROM sessions")
        return [self._row_to_session(r) for r in rows]

    def save(self, session: WorkbenchSession, *, expected_revision: int | None = None,
             expected_row_version: int | None = None) -> WorkbenchSession:
        """整行更新。传入 ``expected_revision`` / ``expected_row_version`` 时做数据库级乐观锁。"""
        prev_row_version = session.row_version
        session.updated_at = utcnow()
        session.row_version = prev_row_version + 1
        values = self._values(session)
        sets = ", ".join(f"{c.strip()} = ?" for c in _SESSION_COLUMNS.split(",")[1:])
        sql = f"UPDATE sessions SET {sets} WHERE session_id = ?"
        params: list[Any] = [*values[1:], session.session_id]
        if expected_revision is not None:
            sql += " AND revision = ?"
            params.append(expected_revision)
        if expected_row_version is not None:
            sql += " AND row_version = ?"
            params.append(expected_row_version)
        with self.db.transaction() as conn:
            if conn.execute(sql, params).rowcount != 1:
                session.row_version = prev_row_version
                row = conn.execute("SELECT revision FROM sessions WHERE session_id = ?",
                                   (session.session_id,)).fetchone()
                raise RevisionConflictError(session.session_id, expected_revision or 0,
                                            row["revision"] if row else None)
        return session

    def delete(self, session_id: str) -> bool:
        return self.db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,)) == 1


# ---------------------------------------------------------------------------
# 开发待办
# ---------------------------------------------------------------------------
class TicketRepo:
    def __init__(self, db: WorkspaceDB):
        self.db = db

    @staticmethod
    def _row(r: Any) -> DevTicket:
        return DevTicket(ticket_id=r["ticket_id"], session_id=r["session_id"], gap_id=r["gap_id"],
                         node_id=r["node_id"], title=r["title"], context=json.loads(r["context_json"]),
                         status=r["status"], assignee=r["assignee"], resolution_note=r["resolution_note"],
                         verified=bool(r["verified"]), spec_revision=r["spec_revision"],
                         created_at=r["created_at"], updated_at=r["updated_at"])

    def create(self, t: DevTicket) -> DevTicket:
        self.db.execute(
            "INSERT INTO tickets(ticket_id, session_id, gap_id, node_id, title, context_json, status, assignee, "
            "resolution_note, verified, spec_revision, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (t.ticket_id, t.session_id, t.gap_id, t.node_id, t.title, _dumps(t.context), t.status, t.assignee,
             t.resolution_note, int(t.verified), t.spec_revision, t.created_at, t.updated_at))
        return t

    def get(self, session_id: str, ticket_id: str) -> DevTicket | None:
        r = self.db.query_one("SELECT * FROM tickets WHERE session_id = ? AND ticket_id = ?", (session_id, ticket_id))
        return self._row(r) if r else None

    def list(self, session_id: str) -> list[DevTicket]:
        return [self._row(r) for r in self.db.query(
            "SELECT * FROM tickets WHERE session_id = ? ORDER BY created_at, ticket_id", (session_id,))]

    def update(self, t: DevTicket) -> DevTicket:
        t.updated_at = utcnow()
        self.db.execute(
            "UPDATE tickets SET title = ?, context_json = ?, status = ?, assignee = ?, resolution_note = ?, "
            "verified = ?, updated_at = ? WHERE ticket_id = ? AND session_id = ?",
            (t.title, _dumps(t.context), t.status, t.assignee, t.resolution_note, int(t.verified), t.updated_at,
             t.ticket_id, t.session_id))
        return t


# ---------------------------------------------------------------------------
# 接口试调验证记录
# ---------------------------------------------------------------------------
class VerificationRepo:
    def __init__(self, db: WorkspaceDB):
        self.db = db

    @staticmethod
    def _row(r: Any) -> VerificationRecord:
        return VerificationRecord(
            verification_id=r["verification_id"], session_id=r["session_id"], node_id=r["node_id"],
            capability_id=r["capability_id"], operation_id=r["operation_id"], contract_hash=r["contract_hash"],
            mapping_hash=r["mapping_hash"], status=r["status"], outcome=r["outcome"], status_code=r["status_code"],
            elapsed_ms=r["elapsed_ms"], request_summary=json.loads(r["request_summary"]),
            response_summary=json.loads(r["response_summary"]), note=r["note"], created_at=r["created_at"])

    def add(self, v: VerificationRecord) -> VerificationRecord:
        self.db.execute(
            "INSERT INTO verifications(verification_id, session_id, node_id, capability_id, operation_id, "
            "contract_hash, mapping_hash, status, outcome, status_code, elapsed_ms, request_summary, "
            "response_summary, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (v.verification_id, v.session_id, v.node_id, v.capability_id, v.operation_id, v.contract_hash,
             v.mapping_hash, v.status, v.outcome, v.status_code, v.elapsed_ms, _dumps(v.request_summary),
             _dumps(v.response_summary), v.note, v.created_at))
        return v

    def list(self, session_id: str, node_id: str | None = None) -> list[VerificationRecord]:
        if node_id is None:
            rows = self.db.query("SELECT * FROM verifications WHERE session_id = ? ORDER BY created_at, rowid",
                                 (session_id,))
        else:
            rows = self.db.query("SELECT * FROM verifications WHERE session_id = ? AND node_id = ? "
                                 "ORDER BY created_at, rowid", (session_id, node_id))
        return [self._row(r) for r in rows]

    def invalidate(self, session_id: str, node_ids: Iterable[str], note: str) -> int:
        """把这些节点仍然有效（verified / mock_verified）的试调记录标为 invalidated。"""
        ids = list(node_ids)
        if not ids:
            return 0
        marks = ", ".join("?" * len(ids))
        return self.db.execute(
            f"UPDATE verifications SET status = 'invalidated', note = ? WHERE session_id = ? AND node_id IN ({marks}) "
            "AND status IN ('verified', 'mock_verified')", (note, session_id, *ids))
