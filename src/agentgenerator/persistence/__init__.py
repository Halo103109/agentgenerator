"""M2 本地持久化：SQLite 工作区数据库（工作流快照 / 会话 / 待办 / 试调记录）+ 托管凭证文件。"""
from .db import SCHEMA_VERSION, WorkspaceDB
from .repos import (
    RevisionConflictError,
    SessionRepo,
    TicketRepo,
    VerificationRepo,
    WorkflowRepo,
    new_id,
)
from .secrets import SecretVault, SecretVaultError, is_secret_ref

__all__ = [
    "SCHEMA_VERSION",
    "WorkspaceDB",
    "WorkflowRepo",
    "SessionRepo",
    "TicketRepo",
    "VerificationRepo",
    "RevisionConflictError",
    "SecretVault",
    "SecretVaultError",
    "is_secret_ref",
    "new_id",
]
