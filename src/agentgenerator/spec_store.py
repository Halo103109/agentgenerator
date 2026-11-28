"""轻量 Spec 版本保存器：每次保存生成带版本号的 YAML 快照，支持读取历史与对比。

目录结构::

    <root>/<bot_name>/v0001.yaml
    <root>/<bot_name>/v0002.yaml
    <root>/<bot_name>/index.json   # [{revision, content_hash, saved_at, message, parent}]
"""
from __future__ import annotations

import difflib
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from agentgenerator.models.spec import AgentSpec, is_identifier

try:  # POSIX 文件锁：跨进程互斥（Windows 上退化为仅进程内线程锁）
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


class InvalidBotNameError(ValueError):
    """bot_name 不是合法标识符（拒绝 ``../`` 等路径遍历）。"""


def _atomic_write_text(path: Path, text: str) -> None:
    """写临时文件 + fsync + os.replace：读者要么看到旧内容，要么看到完整的新内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass
class SpecVersion:
    revision: int
    content_hash: str
    saved_at: str
    message: str = ""
    parent: int | None = None


@dataclass
class SpecDiff:
    from_revision: int
    to_revision: int
    added_nodes: list[str] = field(default_factory=list)
    removed_nodes: list[str] = field(default_factory=list)
    changed_nodes: list[str] = field(default_factory=list)
    added_edges: list[str] = field(default_factory=list)
    removed_edges: list[str] = field(default_factory=list)
    changed_edges: list[str] = field(default_factory=list)
    added_fields: list[str] = field(default_factory=list)
    removed_fields: list[str] = field(default_factory=list)
    other_changes: list[str] = field(default_factory=list)
    text_diff: str = ""

    @property
    def is_empty(self) -> bool:
        return not self.text_diff


class SpecStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._locks: dict[str, threading.RLock] = {}
        self._depth: dict[str, int] = {}  # 持有 RLock 的线程内的嵌套深度（只有锁持有者会读写）
        self._guard = threading.Lock()

    def _dir(self, bot_name: str) -> Path:
        if not is_identifier(bot_name):
            raise InvalidBotNameError(f"bot_name 必须是合法标识符: {bot_name!r}")
        return self.root / bot_name

    @contextmanager
    def lock(self, bot_name: str) -> Iterator[None]:
        """同一 Bot 的版本操作互斥（进程内可重入线程锁 + 跨进程文件锁）。"""
        directory = self._dir(bot_name)
        with self._guard:
            rlock = self._locks.setdefault(bot_name, threading.RLock())
        with rlock:
            # 只在最外层加文件锁：flock 对同进程新开的 fd 不可重入，嵌套加锁（lock() 内调用 save()）会自锁
            depth = self._depth.get(bot_name, 0)
            self._depth[bot_name] = depth + 1
            try:
                if fcntl is None or depth > 0:
                    yield
                    return
                directory.mkdir(parents=True, exist_ok=True)
                with open(directory / ".lock", "a+") as fh:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._depth[bot_name] = depth

    def _index(self, bot_name: str) -> list[dict[str, Any]]:
        path = self._dir(bot_name) / "index.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def list_versions(self, bot_name: str) -> list[SpecVersion]:
        return [SpecVersion(**item) for item in self._index(bot_name)]

    def latest_revision(self, bot_name: str) -> int | None:
        versions = self._index(bot_name)
        return versions[-1]["revision"] if versions else None

    def prepare(self, spec: AgentSpec, *, skip_if_unchanged: bool = True) -> AgentSpec:
        """不落盘，返回 ``save()`` 将会赋予的 revision 的 Spec（用于“先编译成功、再保存版本”）。

        需在 ``with store.lock(bot):`` 内与随后的 ``save()`` 配对使用，保证两者算出同一个 revision。
        """
        index = self._index(spec.bot.name)
        if skip_if_unchanged and index and index[-1]["content_hash"] == spec.content_hash():
            return spec.model_copy(update={"revision": index[-1]["revision"]})
        return spec.model_copy(update={"revision": (index[-1]["revision"] + 1) if index else 1})

    def save(self, spec: AgentSpec, message: str = "", *, skip_if_unchanged: bool = True) -> AgentSpec:
        """保存新版本，返回带新 revision 的 Spec。内容未变时（默认）不产生新版本。加锁 + 原子写入。"""
        bot = spec.bot.name
        with self.lock(bot):
            index = self._index(bot)
            digest = spec.content_hash()
            if skip_if_unchanged and index and index[-1]["content_hash"] == digest:
                return self.load(bot, index[-1]["revision"])
            revision = (index[-1]["revision"] + 1) if index else 1
            saved = spec.model_copy(update={"revision": revision})
            directory = self._dir(bot)
            _atomic_write_text(directory / f"v{revision:04d}.yaml", saved.to_yaml())
            index.append({
                "revision": revision,
                "content_hash": digest,
                "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "message": message,
                "parent": index[-1]["revision"] if index else None,
            })
            _atomic_write_text(directory / "index.json", json.dumps(index, ensure_ascii=False, indent=2))
            return saved

    def rollback(self, bot_name: str, revision: int) -> bool:
        """撤销刚刚写入但尚未发布成功的最新版本（只允许撤销末尾版本，原子重写 index.json 并删掉对应快照）。"""
        with self.lock(bot_name):
            index = self._index(bot_name)
            if not index or index[-1]["revision"] != revision:
                return False
            directory = self._dir(bot_name)
            index.pop()
            _atomic_write_text(directory / "index.json", json.dumps(index, ensure_ascii=False, indent=2))
            snap = directory / f"v{revision:04d}.yaml"
            if snap.exists():
                snap.unlink()
            return True

    def load(self, bot_name: str, revision: int | None = None) -> AgentSpec:
        revision = revision if revision is not None else self.latest_revision(bot_name)
        if revision is None:
            raise FileNotFoundError(f"没有 {bot_name} 的 Spec 版本")
        path = self._dir(bot_name) / f"v{revision:04d}.yaml"
        if not path.exists():
            raise FileNotFoundError(f"版本不存在: {bot_name} v{revision}")
        return AgentSpec.from_yaml(path.read_text(encoding="utf-8"))

    def diff(self, bot_name: str, from_revision: int, to_revision: int) -> SpecDiff:
        old, new = self.load(bot_name, from_revision), self.load(bot_name, to_revision)
        return diff_specs(old, new)


def _by_id(items: list[Any], key: str = "id") -> dict[str, dict[str, Any]]:
    return {getattr(i, key): i.model_dump(mode="json", exclude_none=True) for i in items}


def diff_specs(old: AgentSpec, new: AgentSpec) -> SpecDiff:
    result = SpecDiff(from_revision=old.revision, to_revision=new.revision)
    for kind, o, n in (
        ("nodes", _by_id(old.graph.nodes), _by_id(new.graph.nodes)),
        ("edges", _by_id(old.graph.edges), _by_id(new.graph.edges)),
        ("fields", _by_id(old.state_fields, "name"), _by_id(new.state_fields, "name")),
    ):
        getattr(result, f"added_{kind}").extend(sorted(set(n) - set(o)))
        getattr(result, f"removed_{kind}").extend(sorted(set(o) - set(n)))
        if kind != "fields":
            getattr(result, f"changed_{kind}").extend(sorted(k for k in set(o) & set(n) if o[k] != n[k]))
    for section in ("bot", "source_snapshot", "capabilities"):
        if getattr(old, section) != getattr(new, section):
            result.other_changes.append(section)
    if old.graph.entry != new.graph.entry:
        result.other_changes.append("graph.entry")
    old_text = old.model_copy(update={"revision": 0}).to_yaml().splitlines(keepends=True)
    new_text = new.model_copy(update={"revision": 0}).to_yaml().splitlines(keepends=True)
    result.text_diff = "".join(difflib.unified_diff(old_text, new_text, f"v{old.revision}", f"v{new.revision}"))
    return result
