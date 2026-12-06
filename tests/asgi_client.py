"""Mini client ASGI in-process per i test: nessuna dipendenza, nessuna rete.

Riproduce ciò che fa uvicorn con un body chunked senza Content-Length: consegna il body
come sequenza di eventi `http.request` e, a body finito, `receive()` resta in attesa
finché la risposta non è completa (poi restituisce `http.disconnect`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

from app.config import Settings
from app.server import MemoraApp

TOKEN = "t3st-" + "k" * 40
BOUNDARY = "Memora-" + str(uuid.uuid4())

DISCONNECT = object()  # inserito in un body: il client cade a metà upload


@dataclass
class Response:
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


async def _aiter(body: Any) -> AsyncIterator[Any]:
    if isinstance(body, (bytes, bytearray)):
        yield bytes(body)
    elif hasattr(body, "__aiter__"):
        async for item in body:
            yield item
    else:
        for item in body:
            yield item


async def call(
    app: MemoraApp,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = b"",
    query: str = "",
    client: tuple[str, int] = ("127.0.0.1", 50000),
    merge_last: bool = False,
    timeout: float = 300.0,
) -> Response:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "query_string": query.encode(),
        "headers": [(k.lower().encode(), v.encode("latin-1")) for k, v in (headers or {}).items()],
        "client": client,
        "server": ("testserver", 80),
        "scheme": "http",
    }
    resp = Response()
    done = asyncio.Event()
    it = _aiter(body)
    state = {"finished": False, "pending": None}

    async def nxt() -> Any:
        try:
            return await it.__anext__()
        except StopAsyncIteration:
            return StopAsyncIteration

    async def receive() -> dict[str, Any]:
        if state["finished"]:
            await done.wait()
            return {"type": "http.disconnect"}
        item = state["pending"] if state["pending"] is not None else await nxt()
        state["pending"] = None
        if item is StopAsyncIteration:
            state["finished"] = True
            return {"type": "http.request", "body": b"", "more_body": False}
        if item is DISCONNECT:
            state["finished"] = True
            done.set()
            return {"type": "http.disconnect"}
        if merge_last:
            lookahead = await nxt()
            if lookahead is StopAsyncIteration:
                state["finished"] = True
                return {"type": "http.request", "body": item, "more_body": False}
            state["pending"] = lookahead
        return {"type": "http.request", "body": item, "more_body": True}

    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            resp.status = message["status"]
            resp.headers = {k.decode(): v.decode("latin-1") for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                done.set()

    try:
        await asyncio.wait_for(app(scope, receive, send), timeout)
    finally:
        done.set()
    resp.body = b"".join(chunks)
    return resp


class RunningApp:
    """Esegue il ciclo di vita ASGI (lifespan) dell'applicazione."""

    def __init__(self, app: MemoraApp) -> None:
        self.app = app
        self._in: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._out: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self.app({"type": "lifespan"}, self._in.get, self._out.put))
        await self._in.put({"type": "lifespan.startup"})
        msg = await self._out.get()
        if msg["type"] != "lifespan.startup.complete":
            raise RuntimeError(f"startup fallito: {msg}")

    async def stop(self) -> None:
        await self._in.put({"type": "lifespan.shutdown"})
        await self._out.get()
        assert self._task is not None
        await self._task


def make_settings(root: Path, **overrides: Any) -> Settings:
    params: dict[str, Any] = dict(
        api_token=TOKEN,
        data_dir=root / "data",
        min_free_bytes=1024 * 1024,
        drain_timeout_s=1.0,
    )
    params.update(overrides)
    return Settings(**params)


def new_tmpdir() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="memora-test-", dir=os.environ.get("MEMORA_TEST_TMPDIR"))


# ---- costruzione richieste conformi al contratto -------------------------------------


def make_meta(lesson_id: str | None = None, audio_size: int = 0, **overrides: Any) -> dict[str, Any]:
    lid = lesson_id or str(uuid.uuid4())
    meta: dict[str, Any] = {
        "id": lid,
        "title": "Matematica · 5 dic",
        "subject": "Matematica",
        "notes": "Appunti liberi",
        "createdAt": 1764931200000,
        "startedAt": 1764931200000,
        "durationMs": 5421000,
        "audioFileName": f"{lid}.m4a",
        "audioSizeBytes": audio_size,
        "bookmarks": [{"positionMs": 125000, "createdAt": 1764931325000, "note": ""}],
    }
    meta.update(overrides)
    return meta


def multipart_prefix(meta_json: bytes, *, filename: str | bytes, ctype: str = "audio/mp4", boundary: str = BOUNDARY) -> bytes:
    fname = filename if isinstance(filename, bytes) else filename.encode("utf-8")
    return (
        f"--{boundary}\r\n".encode()
        + b'Content-Disposition: form-data; name="metadata"\r\n'
        + b"Content-Type: application/json; charset=utf-8\r\n\r\n"
        + meta_json
        + f"\r\n--{boundary}\r\n".encode()
        + b'Content-Disposition: form-data; name="audio"; filename="'
        + fname
        + b'"\r\n'
        + f"Content-Type: {ctype}\r\n\r\n".encode()
    )


def multipart_suffix(boundary: str = BOUNDARY) -> bytes:
    return f"\r\n--{boundary}--\r\n".encode()


def auth_headers(key: str | None, token: str | None = TOKEN, boundary: str = BOUNDARY, **extra: str) -> dict[str, str]:
    headers = {"content-type": f"multipart/form-data; boundary={boundary}"}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    if key is not None:
        headers["idempotency-key"] = key
    headers.update(extra)
    return headers


def split(data: bytes, size: int) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


async def upload(
    app: MemoraApp,
    meta: dict[str, Any],
    audio: bytes,
    *,
    key: str | None | bool = True,
    token: str | None = TOKEN,
    chunk_size: int = 65536,
    filename: str | bytes | None = None,
    ctype: str = "audio/mp4",
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> Response:
    """POST /api/v1/lessons come lo fa il client: multipart, chunked, senza Content-Length."""
    meta_json = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    prefix = multipart_prefix(meta_json, filename=filename if filename is not None else f"{meta['id']}.m4a", ctype=ctype)
    body = prefix + audio + multipart_suffix()
    idem = meta["id"] if key is True else (key or None)
    hdrs = auth_headers(idem, token)
    hdrs.update(headers or {})
    return await call(app, "POST", "/api/v1/lessons", headers=hdrs, body=split(body, chunk_size), **kwargs)


def get_headers(token: str | None = TOKEN, **extra: str) -> dict[str, str]:
    h = {"authorization": f"Bearer {token}"} if token else {}
    h.update(extra)
    return h


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def files_under(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
