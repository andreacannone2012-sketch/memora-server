"""Storage su filesystem: la FONTE DI VERITÀ. Il database è solo un indice ricostruibile.

/data/lessons/<id>/audio.<ext>
/data/lessons/<id>/metadata.json     (scritto per ULTIMO: la sua presenza = lezione completa)
/data/tmp/                           upload in corso
Futuro: /data/lessons/<id>/transcript.* e summary.* accanto all'audio.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from .logs import log
from .validation import EXT_TO_CTYPE, UUID_RE

logger = logging.getLogger("memora.storage")

SCHEMA = 1
MAX_RECORD_BYTES = 8 * 1024 * 1024


class StorageError(Exception):
    pass


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_json_atomic(path: Path, obj: Any) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    data = json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


class Storage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.lessons_dir = self.data_dir / "lessons"
        self.tmp_dir = self.data_dir / "tmp"
        self.db_path = self.data_dir / "memora.db"
        self.dirty_marker = self.data_dir / ".reindex-needed"
        self._lock_fd: int | None = None

    # ---- avvio -----------------------------------------------------------
    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.lessons_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o750)
        probe = self.tmp_dir / f".probe-{uuid.uuid4().hex[:6]}"
        try:
            probe.write_bytes(b"x")
            probe.unlink()
        except OSError as exc:
            raise StorageError(
                f"La cartella dati {self.data_dir} non è scrivibile ({exc.strerror}). "
                "Controlla i permessi del volume (il container gira come utente 10001)."
            ) from exc

    def acquire_instance_lock(self) -> None:
        """Una sola istanza per volume: garantisce che /data/tmp all'avvio contenga solo orfani."""
        import fcntl

        fd = os.open(self.data_dir / ".memora.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise StorageError("Un'altra istanza di Memora sta già usando questa cartella dati.") from None
        except OSError:
            log(logger, logging.WARNING, "instance_lock_unsupported")
        self._lock_fd = fd

    def release_instance_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def clean_tmp(self, *, max_age_s: float | None, keep: frozenset[str] | set[str] = frozenset()) -> int:
        """Rimuove i file in /data/tmp. max_age_s=None -> tutto (solo all'avvio)."""
        removed = 0
        now = time.time()
        try:
            entries = list(os.scandir(self.tmp_dir))
        except FileNotFoundError:
            return 0
        for entry in entries:
            if entry.name in keep:
                continue
            try:
                if max_age_s is not None and now - entry.stat(follow_symlinks=False).st_mtime < max_age_s:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=True)
                else:
                    os.unlink(entry.path)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError:
                log(logger, logging.WARNING, "tmp_cleanup_failed")
        return removed

    # ---- percorsi (mai derivati da input del client, salvo id UUID validato) ----
    def free_bytes(self) -> int:
        return shutil.disk_usage(self.data_dir).free

    def new_tmp_path(self) -> Path:
        return self.tmp_dir / f"{uuid.uuid4().hex}.part"

    def lesson_dir(self, lesson_id: str) -> Path:
        if not UUID_RE.fullmatch(lesson_id) or lesson_id != lesson_id.lower():
            raise ValueError("id lezione non valido")
        return self.lessons_dir / lesson_id

    def audio_path(self, lesson_id: str, ext: str) -> Path:
        if ext not in EXT_TO_CTYPE:
            raise ValueError("estensione non ammessa")
        return self.lesson_dir(lesson_id) / f"audio.{ext}"

    def iter_lesson_ids(self) -> list[str]:
        try:
            names = [e.name for e in os.scandir(self.lessons_dir) if e.is_dir(follow_symlinks=False)]
        except FileNotFoundError:
            return []
        return sorted(n for n in names if UUID_RE.fullmatch(n) and n == n.lower())

    def mark_dirty(self) -> None:
        try:
            self.dirty_marker.write_text("1")
        except OSError:
            pass

    # ---- lettura ----------------------------------------------------------
    def load_record(self, lesson_id: str) -> dict[str, Any] | None:
        """Record completo della lezione, o None se assente/incompleto/corrotto."""
        d = self.lesson_dir(lesson_id)
        meta_path = d / "metadata.json"
        try:
            if meta_path.stat().st_size > MAX_RECORD_BYTES:
                return None
            rec = json.loads(meta_path.read_text(encoding="utf-8"))
            lesson, server = rec["lesson"], rec["server"]
            if rec.get("schema") != SCHEMA or lesson["id"] != lesson_id:
                return None
            ext = server["audioExt"]
            if ext not in EXT_TO_CTYPE or not isinstance(server["sha256"], str):
                return None
            if os.path.getsize(d / f"audio.{ext}") != server["audioSizeBytes"]:
                return None
            return rec
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def processing_done(self, lesson_id: str) -> tuple[bool, bool]:
        d = self.lesson_dir(lesson_id)
        try:
            names = os.listdir(d)
        except OSError:
            return False, False
        return (
            any(n.startswith("transcript.") for n in names),
            any(n.startswith("summary.") for n in names),
        )

    # ---- scrittura --------------------------------------------------------
    def commit_upload(
        self,
        lesson: dict[str, Any],
        *,
        tmp_audio: Path,
        ext: str,
        content_type: str,
        size: int,
        sha256: str,
        now_ms: int,
    ) -> tuple[str, dict[str, Any]]:
        """Pubblica in modo atomico un upload già completo e fsync-ato in /data/tmp.

        Ritorna (status, record) con status in created | updated | unchanged.
        Ordine: audio (rename atomico) -> metadata.json (rename atomico, per ultimo).
        """
        lesson_id = lesson["id"]
        d = self.lesson_dir(lesson_id)
        d.mkdir(parents=True, exist_ok=True, mode=0o750)
        previous = self.load_record(lesson_id)

        if previous is not None:
            prev_server = previous["server"]
            same_audio = prev_server["sha256"] == sha256 and prev_server["audioSizeBytes"] == size
            if same_audio:
                _unlink_quiet(tmp_audio)
                if previous["lesson"] == lesson:
                    return "unchanged", previous
                record = {
                    "schema": SCHEMA,
                    "lesson": lesson,
                    "server": {**prev_server, "updatedAt": now_ms},
                }
                _write_json_atomic(d / "metadata.json", record)
                return "updated", record
            old_name = f"audio.{prev_server['audioExt']}"
            received_at = prev_server["receivedAt"]
            status = "updated"
        else:
            old_name = None
            received_at = now_ms
            status = "created"

        new_name = f"audio.{ext}"
        os.replace(tmp_audio, d / new_name)
        _fsync_dir(d)
        record = {
            "schema": SCHEMA,
            "lesson": lesson,
            "server": {
                "audioExt": ext,
                "audioContentType": content_type,
                "audioSizeBytes": size,
                "sha256": sha256,
                "receivedAt": received_at,
                "updatedAt": now_ms,
            },
        }
        _write_json_atomic(d / "metadata.json", record)
        # pulizia di audio con altra estensione (sostituzione o residui di tentativi precedenti)
        for name in os.listdir(d):
            if name.startswith("audio.") and name != new_name:
                _unlink_quiet(d / name)
        if old_name and old_name != new_name:
            _unlink_quiet(d / old_name)
        return status, record


def _unlink_quiet(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        log(logger, logging.WARNING, "unlink_failed")
