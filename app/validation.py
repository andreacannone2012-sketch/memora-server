"""Validazione dei metadati e scelta (sicura) dell'estensione audio."""

from __future__ import annotations

import re
from typing import Any

from .errors import ApiError

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

MAX_TITLE = 300
MAX_SUBJECT = 120
MAX_NOTES = 100_000
MAX_BOOKMARKS = 5_000
MAX_BOOKMARK_NOTE = 10_000
MAX_FILENAME = 255
MAX_EPOCH_MS = 32_503_680_000_000  # anno 3000
MAX_INT = 2**62

# estensione -> Content-Type con cui serviamo il file
EXT_TO_CTYPE = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "aac": "audio/aac",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
    "amr": "audio/amr",
    "3gp": "audio/3gpp",
    "webm": "audio/webm",
}
# Content-Type ammesso -> estensione di ripiego
CTYPE_TO_EXT = {
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/amr": "amr",
    "audio/3gpp": "3gp",
    "audio/webm": "webm",
}


def canonical_uuid(value: object) -> str | None:
    if isinstance(value, str) and UUID_RE.fullmatch(value):
        return value.lower()
    return None


def _bad(field: str, why: str) -> ApiError:
    return ApiError(400, "invalid_metadata", f"Campo '{field}' non valido: {why}.")


def _int(obj: dict[str, Any], key: str, *, required: bool = True, default: int = 0, maximum: int = MAX_INT) -> int:
    if key not in obj or obj[key] is None:
        if required:
            raise _bad(key, "mancante")
        return default
    value = obj[key]
    if isinstance(value, bool):
        raise _bad(key, "deve essere un intero")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int):
        raise _bad(key, "deve essere un intero")
    if value < 0 or value > maximum:
        raise _bad(key, "fuori intervallo")
    return value


def _str(obj: dict[str, Any], key: str, max_len: int, *, required: bool = True) -> str:
    if key not in obj or obj[key] is None:
        if required:
            raise _bad(key, "mancante")
        return ""
    value = obj[key]
    if not isinstance(value, str):
        raise _bad(key, "deve essere una stringa")
    if len(value) > max_len:
        raise _bad(key, f"supera {max_len} caratteri")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _bad(key, "testo non codificabile in UTF-8") from None
    return value


def validate_metadata(obj: object) -> dict[str, Any]:
    """Ritorna i metadati normalizzati (solo campi noti). Solleva ApiError(400)."""
    if not isinstance(obj, dict):
        raise ApiError(400, "invalid_metadata", "Il JSON 'metadata' deve essere un oggetto.")
    lesson_id = canonical_uuid(obj.get("id"))
    if lesson_id is None:
        raise _bad("id", "deve essere un UUID")
    raw_bookmarks = obj.get("bookmarks")
    if raw_bookmarks is None:
        raw_bookmarks = []
    if not isinstance(raw_bookmarks, list):
        raise _bad("bookmarks", "deve essere una lista")
    if len(raw_bookmarks) > MAX_BOOKMARKS:
        raise _bad("bookmarks", f"supera {MAX_BOOKMARKS} elementi")
    bookmarks = []
    for item in raw_bookmarks:
        if not isinstance(item, dict):
            raise _bad("bookmarks", "elemento non valido")
        bookmarks.append(
            {
                "positionMs": _int(item, "positionMs"),
                "createdAt": _int(item, "createdAt", required=False, maximum=MAX_EPOCH_MS),
                "note": _str(item, "note", MAX_BOOKMARK_NOTE, required=False),
            }
        )
    return {
        "id": lesson_id,
        "title": _str(obj, "title", MAX_TITLE),
        "subject": _str(obj, "subject", MAX_SUBJECT, required=False),
        "notes": _str(obj, "notes", MAX_NOTES, required=False),
        "createdAt": _int(obj, "createdAt", maximum=MAX_EPOCH_MS),
        "startedAt": _int(obj, "startedAt", maximum=MAX_EPOCH_MS),
        "durationMs": _int(obj, "durationMs"),
        "audioFileName": _str(obj, "audioFileName", MAX_FILENAME),
        "audioSizeBytes": _int(obj, "audioSizeBytes"),
        "bookmarks": bookmarks,
    }


def _safe_ext(name: str | None) -> str | None:
    """Estensione ammessa ricavata da un nome fornito dal client (mai usato come percorso)."""
    if not name:
        return None
    base = re.split(r"[\\/]", name)[-1]
    if "." not in base:
        return None
    ext = base.rsplit(".", 1)[1].strip().lower()
    return ext if ext in EXT_TO_CTYPE else None


def resolve_audio_extension(
    part_filename: str | None, part_content_type: str | None, metadata_audio_name: str | None
) -> tuple[str, str]:
    """(estensione, content-type di servizio) oppure ApiError(415).

    Il filename del client viene usato SOLO per dedurre un'estensione dall'allowlist.
    """
    ctype = (part_content_type or "").split(";")[0].strip().lower()
    name_ext = _safe_ext(part_filename) or _safe_ext(metadata_audio_name)
    if ctype in CTYPE_TO_EXT:
        ext = name_ext or CTYPE_TO_EXT[ctype]
    elif ctype in ("", "application/octet-stream") and name_ext:
        ext = name_ext
    else:
        raise ApiError(415, "unsupported_media_type", "Formato audio non supportato.")
    return ext, EXT_TO_CTYPE[ext]
