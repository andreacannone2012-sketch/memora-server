"""Piccoli strumenti HTTP/ASGI: Request, Responder, Range."""

from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Iterable

Send = Callable[[dict[str, Any]], Awaitable[None]]

SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


class Request:
    def __init__(self, scope: dict[str, Any]) -> None:
        self.scope = scope
        self.method: str = scope["method"].upper()
        self.path: str = scope.get("path", "/")
        self.query: str = scope.get("query_string", b"").decode("latin-1")
        self.headers: dict[str, list[str]] = {}
        for k, v in scope.get("headers", ()):
            self.headers.setdefault(k.decode("latin-1").lower(), []).append(v.decode("latin-1"))
        client = scope.get("client")
        self.peer: str | None = client[0] if client else None

    def header(self, name: str) -> str | None:
        values = self.headers.get(name)
        return values[0] if values else None

    def header_all(self, name: str) -> list[str]:
        return self.headers.get(name, [])


class Responder:
    def __init__(self, send: Send) -> None:
        self._send = send
        self.started = False
        self.finished = False
        self.status = 0

    async def start(self, status: int, headers: dict[str, str] | None = None) -> None:
        raw: list[tuple[bytes, bytes]] = []
        seen = set()
        for k, v in (headers or {}).items():
            seen.add(k.lower())
            raw.append((k.lower().encode("latin-1"), v.encode("latin-1")))
        if "cache-control" not in seen:
            raw.append((b"cache-control", b"no-store"))
        raw.extend(SECURITY_HEADERS)
        self.started = True
        self.status = status
        await self._send({"type": "http.response.start", "status": status, "headers": raw})

    async def body(self, data: bytes = b"", more: bool = False) -> None:
        await self._send({"type": "http.response.body", "body": data, "more_body": more})
        if not more:
            self.finished = True

    async def json(
        self,
        status: int,
        payload: Any,
        headers: dict[str, str] | None = None,
        *,
        head_only: bool = False,
    ) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        hdrs = {"content-type": "application/json; charset=utf-8", "content-length": str(len(data))}
        hdrs.update(headers or {})
        await self.start(status, hdrs)
        await self.body(b"" if head_only else data)


class RangeNotSatisfiable(Exception):
    pass


_RANGE_RE = re.compile(r"(\d{0,19})-(\d{0,19})")


def parse_range_header(value: str, size: int) -> tuple[int, int] | None:
    """(start, end) inclusivi; None = ignora l'header e servi tutto; RangeNotSatisfiable -> 416."""
    value = value.strip()
    if not value.lower().startswith("bytes="):
        return None
    spec = value[6:].strip()
    if "," in spec:
        return None  # più intervalli: rispondiamo con il file intero (consentito da RFC 9110)
    m = _RANGE_RE.fullmatch(spec)
    if not m:
        return None
    first, last = m.groups()
    if first == "" and last == "":
        return None
    if first == "":
        n = int(last)
        if n == 0 or size == 0:
            raise RangeNotSatisfiable
        return max(0, size - n), size - 1
    start = int(first)
    if start >= size:
        raise RangeNotSatisfiable
    end = size - 1 if last == "" else min(int(last), size - 1)
    if end < start:
        return None
    return start, end
