"""Applicazione ASGI di Memora (ASGI puro: nessun framework, una sola dipendenza di runtime: uvicorn)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
import urllib.parse
from typing import Any

from . import VERSION
from .config import Settings, resolve_client_ip
from .db import Database
from .errors import ApiError, ClientDisconnected
from .httputil import RangeNotSatisfiable, Request, Responder, Send, parse_range_header
from .logs import log
from .multipart import MultipartError, NotMultipart, extract_boundary
from .ratelimit import AuthLimiter
from .storage import Storage, StorageError
from .upload import UploadSession
from .validation import EXT_TO_CTYPE, canonical_uuid

logger = logging.getLogger("memora.http")

COALESCE_BYTES = 1024 * 1024  # accorpa i blocchi da 64 KiB prima di passarli al thread di scrittura
FILE_CHUNK = 256 * 1024
_LESSON_RE = re.compile(r"/api/v1/lessons/([^/]+)(/audio)?")


class MemoraApp:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.storage = Storage(settings.data_dir)
        self.db = Database(self.storage.db_path)
        self.limiter = AuthLimiter(settings.auth_fail_limit, settings.auth_fail_window_s)
        self._token_digest = hashlib.sha256(settings.api_token.encode("utf-8")).digest()
        self.active_ids: set[str] = set()
        self.active_tmp: set[str] = set()
        self.ready = False
        self._sweeper: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ ASGI
    async def __call__(self, scope: dict[str, Any], receive: Any, send: Send) -> None:
        kind = scope["type"]
        if kind == "http":
            await self._http(scope, receive, send)
        elif kind == "lifespan":
            await self._lifespan(receive, send)
        else:  # websocket & co: non supportati
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})

    async def _lifespan(self, receive: Any, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await asyncio.to_thread(self._startup)
                except Exception as exc:  # noqa: BLE001
                    log(logger, logging.CRITICAL, "startup_failed", reason=type(exc).__name__, detail=str(exc))
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                self._sweeper = asyncio.create_task(self._sweep_loop())
                self.ready = True
                log(logger, logging.INFO, "started", version=VERSION, lessons=self._safe_count())
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                self.ready = False
                if self._sweeper:
                    self._sweeper.cancel()
                await asyncio.to_thread(self.storage.release_instance_lock)
                await send({"type": "lifespan.shutdown.complete"})
                return

    def _startup(self) -> None:
        s = self.settings
        self.storage.ensure_dirs()
        self.storage.acquire_instance_lock()
        try:
            # Una sola istanza per volume (lock): quello che c'è in /data/tmp è di un processo morto.
            removed = self.storage.clean_tmp(max_age_s=None)
            fresh = self.db.init()
            has_lessons = bool(self.storage.iter_lesson_ids())
            dirty = self.storage.dirty_marker.exists()
            if s.reindex_on_start == "always" or (s.reindex_on_start == "auto" and (dirty or (fresh and has_lessons))):
                self.db.reindex(self.storage)
                try:
                    self.storage.dirty_marker.unlink()
                except FileNotFoundError:
                    pass
            if removed:
                log(logger, logging.INFO, "tmp_cleaned", files=removed)
        except BaseException:
            self.storage.release_instance_lock()
            raise

    def _safe_count(self) -> int:
        try:
            return self.db.count()
        except Exception:  # noqa: BLE001
            return -1

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                n = await asyncio.to_thread(
                    self.storage.clean_tmp, max_age_s=self.settings.tmp_max_age_s, keep=set(self.active_tmp)
                )
                if n:
                    log(logger, logging.INFO, "tmp_swept", files=n)
            except Exception:  # noqa: BLE001
                log(logger, logging.WARNING, "tmp_sweep_failed")

    # ------------------------------------------------------------------ HTTP
    async def _http(self, scope: dict[str, Any], receive: Any, send: Send) -> None:
        req = Request(scope)
        req.route = "-"  # type: ignore[attr-defined]
        req.ip = resolve_client_ip(  # type: ignore[attr-defined]
            req.peer, req.header("x-forwarded-for"), self.settings.trusted_proxies
        )
        resp = Responder(send)
        t0 = time.monotonic()
        try:
            await self._dispatch(req, receive, resp)
        except ApiError as exc:
            if not resp.started:
                await resp.json(exc.status, {"error": exc.code, "detail": exc.detail}, exc.headers)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("unhandled_error")
            if not resp.started:
                await resp.json(500, {"error": "internal_error", "detail": "Errore interno."}, {"Retry-After": "30"})
        finally:
            log(
                logger,
                logging.INFO if req.route != "health" else logging.DEBUG,  # type: ignore[attr-defined]
                "request",
                method=req.method,
                route=req.route,  # type: ignore[attr-defined]
                status=resp.status,
                ms=int((time.monotonic() - t0) * 1000),
                ip=req.ip,  # type: ignore[attr-defined]
            )

    async def _dispatch(self, req: Request, receive: Any, resp: Responder) -> None:
        path = req.path
        if len(path) > 1 and path.endswith("/"):
            path = path[:-1]
        lesson_id = ""
        if path == "/api/v1/health":
            req.route = "health"  # type: ignore[attr-defined]
            allowed = ("GET", "HEAD")
        elif path == "/api/v1/lessons":
            req.route = "lessons"  # type: ignore[attr-defined]
            allowed = ("GET", "HEAD", "POST")
        else:
            m = _LESSON_RE.fullmatch(path)
            if not m:
                raise ApiError(404, "not_found", "Risorsa inesistente.")
            lesson_id = m.group(1)
            req.route = "lesson_audio" if m.group(2) else "lesson"  # type: ignore[attr-defined]
            allowed = ("GET", "HEAD")

        route = req.route  # type: ignore[attr-defined]
        if route != "health":
            if not self.ready:
                raise ApiError(503, "starting", "Server in avvio.", {"Retry-After": "5"})
            self._authenticate(req)
        if req.method not in allowed:
            raise ApiError(405, "method_not_allowed", "Metodo non consentito.", {"Allow": ", ".join(allowed)})

        head = req.method == "HEAD"
        if route == "health":
            if not self.ready:
                await resp.json(503, {"status": "starting", "version": VERSION}, {"Retry-After": "5"}, head_only=head)
            else:
                await resp.json(200, {"status": "ok", "version": VERSION}, head_only=head)
        elif route == "lessons":
            if req.method == "POST":
                await self._handle_upload(req, receive, resp)
            else:
                await self._handle_list(req, resp)
        else:
            lid = canonical_uuid(lesson_id)
            if lid is None:
                raise ApiError(404, "not_found", "Lezione inesistente.")
            if route == "lesson":
                await self._handle_get(lid, resp, head)
            else:
                await self._handle_audio(req, receive, resp, lid)

    # ------------------------------------------------------------------ auth
    def _authenticate(self, req: Request) -> None:
        ip: str = req.ip  # type: ignore[attr-defined]
        if self.limiter.blocked(ip):
            raise ApiError(
                429,
                "too_many_attempts",
                "Troppi tentativi di autenticazione falliti. Riprova più tardi.",
                {"Retry-After": str(self.limiter.retry_after(ip))},
            )
        scheme, _, credential = (req.header("authorization") or "").partition(" ")
        ok = False
        if scheme.lower() == "bearer" and credential.strip():
            digest = hashlib.sha256(credential.strip().encode("latin-1", "replace")).digest()
            ok = hmac.compare_digest(digest, self._token_digest)
        if not ok:
            self.limiter.record_failure(ip)
            log(logger, logging.WARNING, "auth_failed", ip=ip)
            raise ApiError(
                401, "unauthorized", "Token mancante o non valido.", {"WWW-Authenticate": 'Bearer realm="memora"'}
            )

    # ------------------------------------------------------------------ GET
    async def _handle_list(self, req: Request, resp: Responder) -> None:
        qs = urllib.parse.parse_qs(req.query, keep_blank_values=False)

        def one(name: str) -> str | None:
            vals = qs.get(name)
            return vals[0] if vals else None

        def to_int(name: str, default: int, lo: int, hi: int) -> int:
            raw = one(name)
            if raw is None:
                return default
            if not raw.isdigit() or not (lo <= int(raw) <= hi):
                raise ApiError(400, "invalid_query", f"Parametro '{name}' non valido.")
            return int(raw)

        q = one("q")
        if q is not None and len(q) > 200:
            raise ApiError(400, "invalid_query", "Parametro 'q' troppo lungo.")
        limit = to_int("limit", 50, 1, 200)
        offset = to_int("offset", 0, 0, 10**9)
        try:
            items, total = await asyncio.to_thread(self.db.list_lessons, q, limit, offset)
        except Exception as exc:  # noqa: BLE001
            log(logger, logging.ERROR, "db_error", op="list", exc=type(exc).__name__)
            raise ApiError(503, "index_unavailable", "Indice non disponibile.", {"Retry-After": "10"}) from exc
        await resp.json(
            200, {"items": items, "total": total, "limit": limit, "offset": offset}, head_only=req.method == "HEAD"
        )

    def _lesson_json(self, lesson_id: str) -> dict[str, Any] | None:
        data = self.db.get_lesson(lesson_id)
        if data is not None:
            data.pop("_audioExt", None)
            return data
        rec = self.storage.load_record(lesson_id)  # indice non allineato: il filesystem è la verità
        if rec is None:
            return None
        lesson, server = rec["lesson"], rec["server"]
        return {
            **lesson,
            "audioContentType": server["audioContentType"],
            "sha256": server["sha256"],
            "receivedAt": server["receivedAt"],
            "updatedAt": server["updatedAt"],
            "transcriptStatus": "none",
            "summaryStatus": "none",
        }

    async def _handle_get(self, lesson_id: str, resp: Responder, head: bool) -> None:
        try:
            data = await asyncio.to_thread(self._lesson_json, lesson_id)
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001
            log(logger, logging.ERROR, "db_error", op="get", exc=type(exc).__name__)
            raise ApiError(503, "index_unavailable", "Indice non disponibile.", {"Retry-After": "10"}) from exc
        if data is None:
            raise ApiError(404, "not_found", "Lezione inesistente.")
        await resp.json(200, data, head_only=head)

    async def _handle_audio(self, req: Request, receive: Any, resp: Responder, lesson_id: str) -> None:
        rec = await asyncio.to_thread(self.storage.load_record, lesson_id)
        if rec is None:
            raise ApiError(404, "not_found", "Lezione inesistente.")
        server = rec["server"]
        ext = server["audioExt"]
        path = self.storage.audio_path(lesson_id, ext)
        try:
            size = os.stat(path).st_size
        except OSError:
            raise ApiError(404, "not_found", "Audio non disponibile.") from None
        etag = f'"{server["sha256"]}"'
        headers = {
            "content-type": EXT_TO_CTYPE[ext],
            "accept-ranges": "bytes",
            "etag": etag,
            "cache-control": "private, max-age=0, must-revalidate",
            "content-disposition": f'inline; filename="memora-{lesson_id}.{ext}"',
        }
        inm = req.header("if-none-match")
        if inm and etag in [t.strip() for t in inm.split(",")]:
            await resp.start(304, {k: v for k, v in headers.items() if k in ("etag", "cache-control")})
            await resp.body(b"")
            return
        status, start, length = 200, 0, size
        range_header = req.header("range")
        if_range = req.header("if-range")
        if range_header and (if_range is None or if_range.strip() == etag):
            try:
                rng = parse_range_header(range_header, size)
            except RangeNotSatisfiable:
                await resp.start(416, {**headers, "content-range": f"bytes */{size}", "content-length": "0"})
                await resp.body(b"")
                return
            if rng is not None:
                start, end = rng
                length = end - start + 1
                status = 206
                headers["content-range"] = f"bytes {start}-{end}/{size}"
        headers["content-length"] = str(length)
        await resp.start(status, headers)
        if req.method == "HEAD" or length == 0:
            await resp.body(b"")
            return

        gone = asyncio.Event()

        async def watch() -> None:
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    gone.set()
                    return

        watcher = asyncio.create_task(watch())
        try:
            f = await asyncio.to_thread(open, path, "rb")
            try:
                await asyncio.to_thread(f.seek, start)
                remaining = length
                while remaining > 0 and not gone.is_set():
                    chunk = await asyncio.to_thread(f.read, min(FILE_CHUNK, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    await resp.body(chunk, more=remaining > 0)
                if not resp.finished and not gone.is_set():
                    await resp.body(b"")
            finally:
                f.close()
        finally:
            watcher.cancel()

    # ------------------------------------------------------------------ POST
    async def _drain(self, receive: Any) -> None:
        """Consuma (e scarta) il resto del body, con limiti, prima di rispondere a un errore 4xx:
        chiudere la connessione con dati non letti produrrebbe un RST che può cancellare la risposta."""
        total = 0
        end = time.monotonic() + self.settings.drain_timeout_s
        while total < self.settings.drain_limit_bytes:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            try:
                msg = await asyncio.wait_for(receive(), remaining)
            except asyncio.TimeoutError:
                return
            if msg["type"] != "http.request":
                return
            total += len(msg.get("body", b""))
            if not msg.get("more_body"):
                return

    async def _pump(self, receive: Any, up: UploadSession, started: float) -> None:
        s = self.settings
        deadline = started + s.upload_max_seconds
        pending = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ApiError(408, "upload_timeout", "Upload troppo lento: tempo massimo superato.")
            try:
                msg = await asyncio.wait_for(receive(), min(s.upload_idle_timeout_s, remaining))
            except asyncio.TimeoutError:
                raise ApiError(408, "upload_timeout", "Upload fermo: nessun dato ricevuto.") from None
            if msg["type"] == "http.disconnect":
                raise ClientDisconnected
            if msg["type"] != "http.request":
                continue
            body = msg.get("body", b"")
            more = msg.get("more_body", False)
            if body:
                pending += body
            if pending and (len(pending) >= COALESCE_BYTES or not more):
                chunk = bytes(pending)
                pending.clear()
                await asyncio.to_thread(up.feed, chunk)
            if not more:
                up.body_complete = True
                break
        await asyncio.to_thread(up.finish)

    async def _handle_upload(self, req: Request, receive: Any, resp: Responder) -> None:
        s = self.settings
        started = time.monotonic()
        up = UploadSession(s, self.storage, self.active_tmp)
        try:
            try:
                boundary = extract_boundary(req.header("content-type"))
            except NotMultipart as exc:
                raise ApiError(415, "unsupported_media_type", "Serve multipart/form-data.") from exc
            except MultipartError as exc:
                raise ApiError(400, "bad_multipart", f"Content-Type non valido: {exc}.") from exc

            keys = req.header_all("idempotency-key")
            key = canonical_uuid(keys[0].strip()) if len(keys) == 1 else None
            if key is None:
                raise ApiError(400, "invalid_idempotency_key", "Idempotency-Key mancante o non è un UUID valido.")

            declared_len = req.header("content-length")
            if declared_len and declared_len.isdigit():
                if int(declared_len) > s.max_upload_bytes + s.max_metadata_bytes + 1024 * 1024:
                    raise ApiError(413, "payload_too_large", "Richiesta oltre il limite configurato.")

            if key in self.active_ids:
                raise ApiError(503, "upload_in_progress", "Upload della stessa lezione già in corso.", {"Retry-After": "5"})
            if len(self.active_ids) >= s.max_concurrent_uploads:
                raise ApiError(503, "too_many_uploads", "Troppi upload simultanei.", {"Retry-After": "15"})
            self.active_ids.add(key)
            up.locked = True
            up.begin(boundary, key)

            await self._pump(receive, up, started)
            status, record = await asyncio.to_thread(up.finalize, self.db)
            await resp.json(
                201 if status == "created" else 200,
                {
                    "id": key,
                    "status": status,
                    "audioSizeBytes": record["server"]["audioSizeBytes"],
                    "sha256": record["server"]["sha256"],
                },
            )
            log(
                logger,
                logging.INFO,
                "upload_done",
                id=key,
                status=status,
                bytes=record["server"]["audioSizeBytes"],
                ms=int((time.monotonic() - started) * 1000),
            )
        except ApiError as exc:
            if 400 <= exc.status < 500 and exc.status not in (408, 429) and not up.body_complete:
                await self._drain(receive)
            log(
                logger,
                logging.WARNING,
                "upload_rejected",
                id=up.key,
                status=exc.status,
                code=exc.code,
                bytes=up.audio_bytes,
                ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except ClientDisconnected:
            log(
                logger,
                logging.WARNING,
                "upload_aborted",
                id=up.key,
                bytes=up.audio_bytes,
                ms=int((time.monotonic() - started) * 1000),
            )
            try:  # nessuno la leggerà, ma 503 è la risposta corretta per un upload interrotto
                await resp.json(503, {"error": "upload_interrupted", "detail": "Connessione interrotta."}, {"Retry-After": "30"})
            except Exception:  # noqa: BLE001
                pass
        finally:
            if up.locked and up.key:
                self.active_ids.discard(up.key)
            up.cleanup()


def create_app(settings: Settings) -> MemoraApp:
    return MemoraApp(settings)


__all__ = ["MemoraApp", "create_app", "StorageError"]
