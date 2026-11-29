"""轻量 SQLite 工作区数据库（标准库 ``sqlite3``，线程安全）。

- 单连接 + 进程内可重入锁：FastAPI 线程池中的并发请求串行访问数据库，避免 ``database is locked``；
- WAL 模式 + ``busy_timeout``：跨进程（如 CLI 与服务同时访问）时也能安全等待；
- ``transaction()`` 提供 ``BEGIN IMMEDIATE`` 事务，异常自动回滚；
- 数据库文件权限收紧为 0600（只有当前用户可读写）。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

__all__ = ["WorkspaceDB", "SCHEMA_VERSION"]

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 工作流导入快照（同 workflow_id 重新导入时覆盖）
CREATE TABLE IF NOT EXISTS workflows (
    workflow_id   TEXT PRIMARY KEY,
    name          TEXT,
    ir_json       TEXT NOT NULL,
    source_hash   TEXT NOT NULL,
    import_errors TEXT NOT NULL DEFAULT '[]',
    imported_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflows_hash ON workflows(source_hash);

-- 按 source_hash 永久保存的不可变工作流快照（同 workflow_id 覆盖导入不会污染已有会话的纠错率与出处）
CREATE TABLE IF NOT EXISTS workflow_snapshots (
    source_hash   TEXT PRIMARY KEY,
    workflow_id   TEXT,
    name          TEXT,
    ir_json       TEXT NOT NULL,
    imported_at   TEXT NOT NULL
);

-- 永久含错源哈希：即使同 workflow_id 被覆盖导入，删掉 import_errors 的旧 Spec 仍会被拦下
CREATE TABLE IF NOT EXISTS tainted_sources (
    source_hash  TEXT PRIMARY KEY,
    diagnostics  TEXT NOT NULL,
    recorded_at  TEXT NOT NULL
);

-- 工作台会话（草稿 Spec + 版本号 + 基线 + 对话 + 逐字段出处）
CREATE TABLE IF NOT EXISTS sessions (
    session_id       TEXT PRIMARY KEY,
    workflow_id      TEXT NOT NULL,
    title            TEXT NOT NULL DEFAULT '',
    sample           TEXT,
    spec_json        TEXT NOT NULL,
    revision         INTEGER NOT NULL DEFAULT 0,
    row_version      INTEGER NOT NULL DEFAULT 0,
    baseline_json    TEXT NOT NULL,
    messages         TEXT NOT NULL DEFAULT '[]',
    field_meta       TEXT NOT NULL DEFAULT '{}',
    history_assembly TEXT,
    openapi_url      TEXT,
    openapi_json     TEXT NOT NULL DEFAULT '{}',
    prefill_json     TEXT NOT NULL DEFAULT '[]',
    layout_json      TEXT NOT NULL DEFAULT '{}',
    compiled_json    TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

-- 开发待办
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id        TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    gap_id           TEXT,
    node_id          TEXT,
    title            TEXT NOT NULL,
    context_json     TEXT NOT NULL DEFAULT '{}',
    status           TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'resolved')),
    assignee         TEXT,
    resolution_note  TEXT NOT NULL DEFAULT '',
    verified         INTEGER NOT NULL DEFAULT 0,
    spec_revision    INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tickets_session ON tickets(session_id);

-- 接口试调验证记录（请求 / 响应摘要均已脱敏）
CREATE TABLE IF NOT EXISTS verifications (
    verification_id  TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    node_id          TEXT NOT NULL,
    capability_id    TEXT NOT NULL,
    operation_id     TEXT NOT NULL,
    contract_hash    TEXT NOT NULL,
    mapping_hash     TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('verified', 'mock_verified', 'failed', 'invalidated')),
    outcome          TEXT,
    status_code      INTEGER,
    elapsed_ms       REAL NOT NULL DEFAULT 0,
    request_summary  TEXT NOT NULL DEFAULT '{}',
    response_summary TEXT NOT NULL DEFAULT '{}',
    note             TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verifications_node ON verifications(session_id, node_id);
"""


class WorkspaceDB:
    """工作区数据库连接（进程内共享，线程安全）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._savepoint_seq = 0
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 10000")
            if str(path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.executescript(_SCHEMA)
            # 幂等迁移：旧版库自动补齐 sessions.row_version / layout_json
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "row_version" not in cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN row_version INTEGER NOT NULL DEFAULT 0")
            if "layout_json" not in cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN layout_json TEXT NOT NULL DEFAULT '{}'")
            self._conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                               (str(SCHEMA_VERSION),))
        if str(path) != ":memory:":
            for candidate in (self.path, Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
                if candidate.exists():
                    try:
                        os.chmod(candidate, 0o600)
                    except OSError:  # pragma: no cover - 非 POSIX 文件系统
                        pass

    # ---- 基础访问 ---------------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` 写事务（嵌套调用使用 ``SAVEPOINT``，内层异常独立回滚）。"""
        with self._lock:
            if self._conn.in_transaction:
                self._savepoint_seq += 1
                sp = f"sp_{self._savepoint_seq}"
                self._conn.execute(f"SAVEPOINT {sp}")
                try:
                    yield self._conn
                except BaseException:
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    self._conn.execute(f"RELEASE SAVEPOINT {sp}")
                    raise
                self._conn.execute(f"RELEASE SAVEPOINT {sp}")
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def query(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> int:
        """执行写语句（自动包在事务里），返回受影响行数。"""
        with self.transaction() as conn:
            return conn.execute(sql, params).rowcount

    def schema_version(self) -> int:
        row = self.query_one("SELECT value FROM meta WHERE key = 'schema_version'")
        return int(row["value"]) if row else 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()
