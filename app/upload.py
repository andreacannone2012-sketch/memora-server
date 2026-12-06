"""Sessione di upload: collega il parser multipart ai sink (metadata in RAM, audio su file)."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database
from .errors import ApiError
from .logs import log
from .multipart import MultipartError, PartHeaders, StreamingMultipart
from .storage import Storage
from .validation import resolve_audio_extension, validate_metadata

logger = logging.getLogger("memora.upload")

SYNC_EVERY = 256 * 1024 * 1024  # fdatasync periodico: il fsync finale resta breve
_fdatasync = getattr(os, "fdatasync", os.fsync)


def map_oserror(exc: OSError) -> ApiError:
    """Errori di I/O -> sempre 5xx (il client riprova): non sono colpa della richiesta."""
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return ApiError(507, "insufficient_storage", "Spazio su disco insufficiente.", {"Retry-After": "60"})
    log(logger, logging.ERROR, "io_error", errno=exc.errno)
    return ApiError(500, "io_error", "Errore di scrittura sul server.", {"Retry-After": "30"})


def _reject_constant(name: str) -> None:
    raise ValueError(name)


class _NullSink:
    def write(self, data: bytes | memoryview) -> None:
        pass

    def close(self) -> None:
        pass

    def abort(self) -> None:
        pass


class _MetadataSink:
    def __init__(self, session: "UploadSession", limit: int) -> None:
        self._session = session
        self._limit = limit
        self._buf = bytearray()

    def write(self, data: bytes | memoryview) -> None:
        self._buf += data
        if len(self._buf) > self._limit:
            raise ApiError(413, "metadata_too_large", "Il JSON 'metadata' supera il limite consentito.")

    def close(self) -> None:
        self._session.accept_metadata(bytes(self._buf))

    def abort(self) -> None:
        self._buf.clear()


class AudioSink:
    def __init__(self, path: Path, declared: int, max_bytes: int) -> None:
        self.path = path
        self.declared = declared
        self.max_bytes = max_bytes
        self.size = 0
        self.closed = False
        self.digest: str | None = None
        self._sha = hashlib.sha256()
        self._since_sync = 0
        try:
            self._fd: int | None = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        except OSError as exc:
            raise map_oserror(exc) from exc

    def write(self, data: bytes | memoryview) -> None:
        view = data if isinstance(data, memoryview) else memoryview(data)
        n = len(view)
        self.size += n
        if self.size > self.max_bytes:
            raise ApiError(413, "payload_too_large", "File audio oltre il limite configurato.")
        if self.size > self.declared:
            raise ApiError(422, "audio_size_mismatch", "L'audio ricevuto supera audioSizeBytes.")
        assert self._fd is not None
        self._sha.update(view)
        try:
            while view:
                view = view[os.write(self._fd, view) :]
            self._since_sync += n
            if self._since_sync >= SYNC_EVERY:
                _fdatasync(self._fd)
                self._since_sync = 0
        except OSError as exc:
            raise map_oserror(exc) from exc

    def close(self) -> None:
        assert self._fd is not None
        try:
            os.fsync(self._fd)
        except OSError as exc:
            raise map_oserror(exc) from exc
        finally:
            os.close(self._fd)
            self._fd = None
        self.digest = self._sha.hexdigest()
        self.closed = True

    def abort(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


class UploadSession:
    def __init__(self, settings: Settings, storage: Storage, active_tmp: set[str]) -> None:
        self.settings = settings
        self.storage = storage
        self._active_tmp = active_tmp
        self.key: str | None = None
        self.locked = False
        self.body_complete = False
        self.lesson: dict[str, Any] | None = None
        self.audio: AudioSink | None = None
        self.audio_ext = ""
        self.audio_ctype = ""
        self._metadata_seen = False
        self._tmp_paths: list[Path] = []
        self._parser: StreamingMultipart | None = None

    @property
    def audio_bytes(self) -> int:
        return self.audio.size if self.audio else 0

    def begin(self, boundary: bytes, key: str) -> None:
        self.key = key
        self._parser = StreamingMultipart(boundary, self._open_part, max_parts=4)

    # eseguiti in un thread (to_thread), sempre in sequenza
    def feed(self, chunk: bytes) -> None:
        assert self._parser is not None
        try:
            self._parser.feed(chunk)
        except MultipartError as exc:
            raise ApiError(400, "bad_multipart", f"Body multipart non valido: {exc}.") from exc

    def finish(self) -> None:
        assert self._parser is not None
        try:
            self._parser.finish()
        except MultipartError as exc:
            raise ApiError(400, "bad_multipart", f"Body multipart non valido: {exc}.") from exc

    def _open_part(self, headers: PartHeaders):
        name = headers.name
        if name == "metadata":
            if self._metadata_seen:
                raise ApiError(400, "bad_multipart", "Parte 'metadata' duplicata.")
            self._metadata_seen = True
            return _MetadataSink(self, self.settings.max_metadata_bytes)
        if name == "audio":
            if self.lesson is None:
                raise ApiError(400, "bad_multipart", "La parte 'metadata' deve precedere 'audio'.")
            if self.audio is not None:
                raise ApiError(400, "bad_multipart", "Parte 'audio' duplicata.")
            ext, ctype = resolve_audio_extension(
                headers.filename, headers.content_type, self.lesson["audioFileName"]
            )
            declared = self.lesson["audioSizeBytes"]
            try:
                free = self.storage.free_bytes()
            except OSError as exc:
                raise map_oserror(exc) from exc
            if free < declared + self.settings.min_free_bytes:
                raise ApiError(
                    507, "insufficient_storage", "Spazio su disco insufficiente.", {"Retry-After": "60"}
                )
            path = self.storage.new_tmp_path()
            self._tmp_paths.append(path)
            self._active_tmp.add(path.name)
            self.audio = AudioSink(path, declared, self.settings.max_upload_bytes)
            self.audio_ext, self.audio_ctype = ext, ctype
            return self.audio
        return _NullSink()  # parti sconosciute: scartate

    def accept_metadata(self, raw: bytes) -> None:
        try:
            obj = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ApiError(400, "invalid_metadata", "Il campo 'metadata' non è JSON valido.") from None
        lesson = validate_metadata(obj)
        if lesson["id"] != self.key:
            raise ApiError(400, "idempotency_mismatch", "Idempotency-Key diverso da metadata.id.")
        if lesson["audioSizeBytes"] > self.settings.max_upload_bytes:
            raise ApiError(413, "payload_too_large", "File audio oltre il limite configurato.")
        self.lesson = lesson

    def finalize(self, db: Database) -> tuple[str, dict[str, Any]]:
        if self.lesson is None:
            raise ApiError(400, "missing_metadata", "Parte 'metadata' mancante.")
        audio = self.audio
        if audio is None or not audio.closed or audio.digest is None:
            raise ApiError(400, "missing_audio", "Parte 'audio' mancante o incompleta.")
        if audio.size != self.lesson["audioSizeBytes"]:
            raise ApiError(422, "audio_size_mismatch", "I byte audio ricevuti non coincidono con audioSizeBytes.")
        try:
            status, record = self.storage.commit_upload(
                self.lesson,
                tmp_audio=audio.path,
                ext=self.audio_ext,
                content_type=self.audio_ctype,
                size=audio.size,
                sha256=audio.digest,
                now_ms=int(time.time() * 1000),
            )
        except OSError as exc:
            raise map_oserror(exc) from exc
        try:
            db.upsert_lesson(record)
        except Exception:
            # i file sono al sicuro: l'indice si ripara con `reindex` (anche automatico al prossimo avvio)
            log(logger, logging.ERROR, "db_index_failed", id=self.key)
            self.storage.mark_dirty()
        return status, record

    def cleanup(self) -> None:
        if self._parser is not None:
            try:
                self._parser.abort()
            except Exception:
                pass
        if self.audio is not None:
            self.audio.abort()
        for path in self._tmp_paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                log(logger, logging.WARNING, "tmp_unlink_failed")
            self._active_tmp.discard(path.name)
