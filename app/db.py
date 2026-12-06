"""Indice SQLite (WAL) con FTS5. Ricostruibile dal filesystem con `python -m app reindex`."""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .logs import log
from .storage import Storage

logger = logging.getLogger("memora.db")

USER_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lessons (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  subject TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  started_at INTEGER NOT NULL,
  duration_ms INTEGER NOT NULL,
  audio_file_name TEXT NOT NULL,
  audio_ext TEXT NOT NULL,
  audio_content_type TEXT NOT NULL,
  audio_size_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  received_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  transcript_status TEXT NOT NULL DEFAULT 'none'
    CHECK (transcript_status IN ('none','queued','done','error')),
  summary_status TEXT NOT NULL DEFAULT 'none'
    CHECK (summary_status IN ('none','queued','done','error'))
);
CREATE INDEX IF NOT EXISTS idx_lessons_created ON lessons(created_at DESC, seq DESC);

CREATE TABLE IF NOT EXISTS bookmarks (
  lesson_id TEXT NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL,
  position_ms INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (lesson_id, idx)
);

CREATE VIRTUAL TABLE IF NOT EXISTS lessons_fts USING fts5(
  title, subject, notes,
  content='lessons', content_rowid='seq',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS lessons_ai AFTER INSERT ON lessons BEGIN
  INSERT INTO lessons_fts(rowid, title, subject, notes) VALUES (new.seq, new.title, new.subject, new.notes);
END;
CREATE TRIGGER IF NOT EXISTS lessons_ad AFTER DELETE ON lessons BEGIN
  INSERT INTO lessons_fts(lessons_fts, rowid, title, subject, notes)
    VALUES ('delete', old.seq, old.title, old.subject, old.notes);
END;
CREATE TRIGGER IF NOT EXISTS lessons_au AFTER UPDATE ON lessons BEGIN
  INSERT INTO lessons_fts(lessons_fts, rowid, title, subject, notes)
    VALUES ('delete', old.seq, old.title, old.subject, old.notes);
  INSERT INTO lessons_fts(rowid, title, subject, notes) VALUES (new.seq, new.title, new.subject, new.notes);
END;
"""

UPSERT_SQL = """
INSERT INTO lessons (
  id, title, subject, notes, created_at, started_at, duration_ms,
  audio_file_name, audio_ext, audio_content_type, audio_size_bytes, sha256,
  received_at, updated_at, transcript_status, summary_status
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(id) DO UPDATE SET
  title=excluded.title, subject=excluded.subject, notes=excluded.notes,
  created_at=excluded.created_at, started_at=excluded.started_at, duration_ms=excluded.duration_ms,
  audio_file_name=excluded.audio_file_name, audio_ext=excluded.audio_ext,
  audio_content_type=excluded.audio_content_type, audio_size_bytes=excluded.audio_size_bytes,
  sha256=excluded.sha256, received_at=excluded.received_at, updated_at=excluded.updated_at
"""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
        finally:
            conn.close()

    def init(self) -> bool:
        """Crea/aggiorna lo schema. Ritorna True se il database è stato appena creato (vuoto)."""
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            version = c.execute("PRAGMA user_version").fetchone()[0]
            fresh = version == 0
            if version > USER_VERSION:
                raise RuntimeError("Il database è stato creato da una versione più recente di Memora.")
            try:
                c.executescript(SCHEMA_SQL)
            except sqlite3.OperationalError as exc:
                raise RuntimeError(f"SQLite senza supporto FTS5 o schema non valido: {exc}") from exc
            c.execute(f"PRAGMA user_version={USER_VERSION}")
            return fresh

    # ---- scrittura -------------------------------------------------------
    def _upsert(self, c: sqlite3.Connection, record: dict[str, Any], t_status: str, s_status: str) -> None:
        lesson, server = record["lesson"], record["server"]
        prev = c.execute("SELECT sha256 FROM lessons WHERE id=?", (lesson["id"],)).fetchone()
        c.execute(
            UPSERT_SQL,
            (
                lesson["id"], lesson["title"], lesson["subject"], lesson["notes"],
                lesson["createdAt"], lesson["startedAt"], lesson["durationMs"],
                lesson["audioFileName"], server["audioExt"], server["audioContentType"],
                server["audioSizeBytes"], server["sha256"], server["receivedAt"], server["updatedAt"],
                t_status, s_status,
            ),
        )  # fmt: skip
        if prev is not None and prev["sha256"] != server["sha256"]:
            # audio sostituito: eventuali trascrizioni/riassunti non sono più allineati
            c.execute("UPDATE lessons SET transcript_status='none', summary_status='none' WHERE id=?", (lesson["id"],))
        c.execute("DELETE FROM bookmarks WHERE lesson_id=?", (lesson["id"],))
        c.executemany(
            "INSERT INTO bookmarks(lesson_id, idx, position_ms, created_at, note) VALUES (?,?,?,?,?)",
            [
                (lesson["id"], i, b["positionMs"], b["createdAt"], b["note"])
                for i, b in enumerate(lesson["bookmarks"])
            ],
        )

    def upsert_lesson(self, record: dict[str, Any]) -> None:
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                self._upsert(c, record, "none", "none")
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def reindex(self, storage: Storage) -> int:
        """Ricostruisce l'indice dal filesystem. Ritorna il numero di lezioni indicizzate."""
        records: list[tuple[dict[str, Any], bool, bool]] = []
        skipped = 0
        for lesson_id in storage.iter_lesson_ids():
            rec = storage.load_record(lesson_id)
            if rec is None:
                skipped += 1
                continue
            t_done, s_done = storage.processing_done(lesson_id)
            records.append((rec, t_done, s_done))
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                old = {
                    r["id"]: (r["transcript_status"], r["summary_status"])
                    for r in c.execute("SELECT id, transcript_status, summary_status FROM lessons")
                }
                c.execute("DELETE FROM bookmarks")
                c.execute("DELETE FROM lessons")
                for rec, t_done, s_done in records:
                    prev_t, prev_s = old.get(rec["lesson"]["id"], ("none", "none"))
                    t = "done" if t_done else (prev_t if prev_t in ("queued", "error") else "none")
                    s = "done" if s_done else (prev_s if prev_s in ("queued", "error") else "none")
                    self._upsert(c, rec, t, s)
                c.execute("INSERT INTO lessons_fts(lessons_fts) VALUES ('rebuild')")
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        log(logger, logging.INFO, "reindex_done", lessons=len(records), skipped=skipped)
        return len(records)

    # ---- lettura ---------------------------------------------------------
    def count(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM lessons").fetchone()[0]

    def list_lessons(self, q: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        params: list[Any] = []
        if q:
            tokens = re.findall(r"\w+", q)[:10]
            if not tokens:
                return [], 0
            params.append(" ".join(f'"{t}"*' for t in tokens))
            from_sql = "FROM lessons_fts f JOIN lessons l ON l.seq = f.rowid WHERE lessons_fts MATCH ?"
        else:
            from_sql = "FROM lessons l WHERE 1=1"
        with self._conn() as c:
            total = c.execute(f"SELECT COUNT(*) {from_sql}", params).fetchone()[0]
            rows = c.execute(
                f"""SELECT l.id, l.title, l.subject, l.created_at, l.started_at, l.duration_ms,
                           l.audio_size_bytes, l.sha256, l.received_at, l.updated_at,
                           l.transcript_status, l.summary_status,
                           (SELECT COUNT(*) FROM bookmarks b WHERE b.lesson_id = l.id) AS bookmark_count
                    {from_sql} ORDER BY l.created_at DESC, l.seq DESC LIMIT ? OFFSET ?""",
                [*params, limit, offset],
            ).fetchall()
        items = [
            {
                "id": r["id"], "title": r["title"], "subject": r["subject"],
                "createdAt": r["created_at"], "startedAt": r["started_at"], "durationMs": r["duration_ms"],
                "audioSizeBytes": r["audio_size_bytes"], "sha256": r["sha256"],
                "receivedAt": r["received_at"], "updatedAt": r["updated_at"],
                "bookmarkCount": r["bookmark_count"],
                "transcriptStatus": r["transcript_status"], "summaryStatus": r["summary_status"],
            }
            for r in rows
        ]  # fmt: skip
        return items, total

    def get_lesson(self, lesson_id: str) -> dict[str, Any] | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM lessons WHERE id=?", (lesson_id,)).fetchone()
            if r is None:
                return None
            marks = c.execute(
                "SELECT position_ms, created_at, note FROM bookmarks WHERE lesson_id=? ORDER BY idx", (lesson_id,)
            ).fetchall()
        return {
            "id": r["id"], "title": r["title"], "subject": r["subject"], "notes": r["notes"],
            "createdAt": r["created_at"], "startedAt": r["started_at"], "durationMs": r["duration_ms"],
            "audioFileName": r["audio_file_name"], "audioSizeBytes": r["audio_size_bytes"],
            "audioContentType": r["audio_content_type"], "sha256": r["sha256"],
            "receivedAt": r["received_at"], "updatedAt": r["updated_at"],
            "bookmarks": [
                {"positionMs": m["position_ms"], "createdAt": m["created_at"], "note": m["note"]} for m in marks
            ],
            "transcriptStatus": r["transcript_status"], "summaryStatus": r["summary_status"],
            "_audioExt": r["audio_ext"],
        }  # fmt: skip
