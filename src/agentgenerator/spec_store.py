"""轻量 Spec 版本保存器：每次保存生成带版本号的 YAML 快照，支持读取历史与对比。

目录结构::

    <root>/<bot_name>/v0001.yaml
    <root>/<bot_name>/v0002.yaml
    <root>/<bot_name>/index.json   # [{revision, content_hash, saved_at, message, parent}]
"""
from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentgenerator.models.spec import AgentSpec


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

    def _dir(self, bot_name: str) -> Path:
        return self.root / bot_name

    def _index(self, bot_name: str) -> list[dict[str, Any]]:
        path = self._dir(bot_name) / "index.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def list_versions(self, bot_name: str) -> list[SpecVersion]:
        return [SpecVersion(**item) for item in self._index(bot_name)]

    def latest_revision(self, bot_name: str) -> int | None:
        versions = self._index(bot_name)
        return versions[-1]["revision"] if versions else None

    def save(self, spec: AgentSpec, message: str = "", *, skip_if_unchanged: bool = True) -> AgentSpec:
        """保存新版本，返回带新 revision 的 Spec。内容未变时（默认）不产生新版本。"""
        bot = spec.bot.name
        index = self._index(bot)
        digest = spec.content_hash()
        if skip_if_unchanged and index and index[-1]["content_hash"] == digest:
            return self.load(bot, index[-1]["revision"])
        revision = (index[-1]["revision"] + 1) if index else 1
        saved = spec.model_copy(update={"revision": revision})
        directory = self._dir(bot)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"v{revision:04d}.yaml").write_text(saved.to_yaml(), encoding="utf-8")
        index.append({
            "revision": revision,
            "content_hash": digest,
            "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "message": message,
            "parent": index[-1]["revision"] if index else None,
        })
        (directory / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        return saved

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
