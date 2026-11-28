"""平台侧出站网络策略：只读方法、主机白名单、URL 合法性（供 Spec 校验、OpenAPI 读取与托管运行共用）。

生成包里的 ``runtime_lib/http.py`` 有一份等价的最小实现（生成包零私有依赖，不能 import 本模块）。
"""
from __future__ import annotations

from typing import Collection, Iterable
from urllib.parse import urlsplit

__all__ = [
    "DEFAULT_ALLOWED_HOSTS",
    "READ_ONLY_METHODS",
    "HTTP_METHODS",
    "OutboundPolicyError",
    "host_of",
    "origin_of",
    "normalize_origins",
    "parse_hosts",
    "check_url_allowed",
]

DEFAULT_ALLOWED_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost"})
READ_ONLY_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


class OutboundPolicyError(ValueError):
    """URL 不是 http(s) 或主机不在白名单内。"""


def host_of(url: str) -> str | None:
    """返回 URL 的主机名（小写，去掉端口与 userinfo）；不是 http(s) 绝对 URL 时返回 None。"""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return parts.hostname.lower()


_DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_of(url: str) -> str | None:
    """标准化 origin：``scheme://host:port``（小写，补全默认端口，去掉 userinfo / 路径）；非 http(s) 返回 None。"""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if ":" in host:  # IPv6
        host = f"[{host}]"
    return f"{scheme}://{host}:{port or _DEFAULT_PORTS[scheme]}"


def normalize_origins(urls: Iterable[str]) -> frozenset[str]:
    return frozenset(o for o in (origin_of(u) for u in urls) if o)


def parse_hosts(value: str | Iterable[str] | None) -> frozenset[str]:
    """``"a.com, 127.0.0.1"`` 或可迭代对象 → 小写主机名集合。"""
    if value is None:
        return frozenset()
    items = value.split(",") if isinstance(value, str) else value
    return frozenset(h.strip().lower() for h in items if h and h.strip())


def check_url_allowed(url: str, allowed_hosts: Collection[str]) -> str:
    """校验 URL 为 http(s) 且主机在白名单内，返回主机名；否则抛 OutboundPolicyError。"""
    host = host_of(url)
    if host is None:
        raise OutboundPolicyError(f"只允许 http:// 或 https:// 绝对地址: {url!r}")
    allowed = {h.lower() for h in allowed_hosts}
    if host not in allowed:
        raise OutboundPolicyError(f"目标主机 {host!r} 不在出站白名单 {sorted(allowed)} 内")
    return host
