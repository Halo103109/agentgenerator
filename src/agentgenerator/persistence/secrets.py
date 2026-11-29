"""托管凭证存储：凭证值只落在本地受控文件（权限 0600），与工作区数据库分开存放。

- 对外（API / 日志 / 会话 / 对话）永远只暴露 ``secret_ref``、``configured`` 与绑定的 origin，不暴露明文；
- 每个凭证保存时绑定允许发往的 origin（``scheme://host:port``），托管运行时与试调都按此强制校验；
- 写入采用临时文件 + ``os.replace`` 原子替换。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from agentgenerator.models.workbench import utcnow

__all__ = ["SecretVault", "SecretVaultError", "SECRET_REF_PATTERN", "is_secret_ref"]

SECRET_REF_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"
_SECRET_REF = re.compile(SECRET_REF_PATTERN)
MAX_SECRET_LENGTH = 8192


class SecretVaultError(RuntimeError):
    """托管凭证文件损坏或无法读取时抛出（绝不静默清空已有凭证）。"""


def is_secret_ref(value: str) -> bool:
    return isinstance(value, str) and bool(_SECRET_REF.match(value))


class SecretVault:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()

    # ---- 内部 -------------------------------------------------------------
    @contextmanager
    def _locked(self) -> Iterator[None]:
        """进程内线程锁 + POSIX 跨进程文件锁（Windows 回退为进程内锁）。"""
        with self._lock:
            if fcntl is None:
                yield
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.parent / f".{self.path.name}.lock"
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if hasattr(os, "fchmod"):
                    try:
                        os.fchmod(fd, 0o600)
                    except OSError:  # pragma: no cover
                        pass
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise SecretVaultError(f"托管凭证文件损坏或无法读取（拒绝静默清空）: {self.path}: {type(exc).__name__}") from None
        if not isinstance(data, dict):
            raise SecretVaultError(f"托管凭证文件格式损坏（顶层不是对象）: {self.path}")
        return data

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".secrets.", suffix=".tmp", dir=self.path.parent)
        try:
            if hasattr(os, "fchmod"):
                try:
                    os.fchmod(fd, 0o600)
                except OSError:  # pragma: no cover - 非 POSIX 文件系统
                    pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:  # pragma: no cover - 非 POSIX 文件系统
                pass
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ---- 公共接口 ---------------------------------------------------------
    def put(self, secret_ref: str, value: str, origins: list[str]) -> dict[str, Any]:
        if not is_secret_ref(secret_ref):
            raise ValueError(f"secret_ref 必须是环境变量风格的名字: {secret_ref!r}")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("凭证值不能为空")
        if len(value) > MAX_SECRET_LENGTH:
            raise ValueError("凭证值过长")
        with self._locked():
            data = self._read()
            data[secret_ref] = {"value": value.strip(), "origins": sorted(set(origins)), "updated_at": utcnow()}
            self._write(data)
            return self.describe(secret_ref, data)  # type: ignore[return-value]

    def delete(self, secret_ref: str) -> bool:
        with self._locked():
            data = self._read()
            if secret_ref not in data:
                return False
            data.pop(secret_ref)
            self._write(data)
            return True

    def get_value(self, secret_ref: str) -> str | None:
        """仅供平台内部注入运行时 / 试调使用，绝不能出现在 API 响应里。"""
        with self._locked():
            item = self._read().get(secret_ref)
            return item.get("value") if item else None

    def values(self) -> dict[str, str]:
        with self._locked():
            return {k: v["value"] for k, v in self._read().items() if isinstance(v, dict) and v.get("value")}

    def origins(self) -> dict[str, list[str]]:
        with self._locked():
            return {k: list(v.get("origins") or []) for k, v in self._read().items() if isinstance(v, dict)}

    def describe(self, secret_ref: str, data: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if data is None:
            with self._locked():
                data = self._read()
        item = data.get(secret_ref)
        if not isinstance(item, dict):
            return None
        return {"secret_ref": secret_ref, "configured": bool(item.get("value")), "source": "vault",
                "origins": list(item.get("origins") or []), "updated_at": item.get("updated_at")}

    def list(self) -> list[dict[str, Any]]:
        with self._locked():
            data = self._read()
        return [d for k in sorted(data) if (d := self.describe(k, data)) is not None]
