"""Parser multipart/form-data in STREAMING, senza dipendenze.

Riceve il body a pezzi (`feed`) e consegna i dati di ogni parte a uno `Sink`,
senza mai tenere in memoria più di (pezzo corrente + lunghezza del delimitatore).
Funziona con body chunked senza Content-Length.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Protocol


class MultipartError(Exception):
    """Body non conforme a multipart/form-data."""


class NotMultipart(MultipartError):
    """Content-Type non è multipart/form-data."""


class Sink(Protocol):
    def write(self, data: bytes | memoryview) -> None: ...
    def close(self) -> None: ...  # la parte è finita regolarmente
    def abort(self) -> None: ...  # parsing interrotto


@dataclass
class PartHeaders:
    name: str | None
    filename: str | None
    content_type: str | None
    raw: dict[str, str] = field(default_factory=dict)


_BOUNDARY_RE = re.compile(r"^[0-9A-Za-z'()+_,\-./:=?]{1,70}$")
_PARAM_RE = re.compile(r';\s*([A-Za-z0-9_*\-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;]*))')


def _params(value: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _PARAM_RE.finditer(";" + value if not value.lstrip().startswith(";") else value):
        key = m.group(1).lower()
        if m.group(2) is not None:
            val = re.sub(r"\\(.)", r"\1", m.group(2))
        else:
            val = (m.group(3) or "").strip()
        out.setdefault(key, val)
    return out


def extract_boundary(content_type: str | None) -> bytes:
    if not content_type:
        raise NotMultipart("Content-Type mancante")
    main, _, rest = content_type.partition(";")
    if main.strip().lower() != "multipart/form-data":
        raise NotMultipart("Content-Type deve essere multipart/form-data")
    boundary = _params(";" + rest).get("boundary")
    if not boundary or not _BOUNDARY_RE.match(boundary):
        raise MultipartError("boundary mancante o non valido")
    return boundary.encode("ascii")


def _parse_headers(blob: bytes) -> PartHeaders:
    text = blob.decode("latin-1")
    headers: dict[str, str] = {}
    last: str | None = None
    for line in text.split("\r\n"):
        if not line:
            continue
        if line[0] in " \t" and last is not None:  # obs-fold
            headers[last] += " " + line.strip()
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip():
            raise MultipartError("header di parte malformato")
        last = name.strip().lower()
        headers[last] = value.strip()
    disposition = headers.get("content-disposition")
    if disposition is None:
        raise MultipartError("Content-Disposition mancante")
    kind, _, rest = disposition.partition(";")
    if kind.strip().lower() != "form-data":
        raise MultipartError("Content-Disposition deve essere form-data")
    params = _params(";" + rest)
    return PartHeaders(
        name=params.get("name"),
        filename=params.get("filename"),
        content_type=headers.get("content-type"),
        raw=headers,
    )


_PREAMBLE, _AFTER_DELIM, _HEADERS, _BODY, _DONE = range(5)


class StreamingMultipart:
    def __init__(
        self,
        boundary: bytes,
        open_part: Callable[[PartHeaders], Sink],
        *,
        max_header_bytes: int = 16 * 1024,
        max_parts: int = 8,
    ) -> None:
        self._delim = b"\r\n--" + boundary
        self._keep = len(self._delim) - 1
        self._open_part = open_part
        self._max_header = max_header_bytes
        self._max_parts = max_parts
        self._buf = b"\r\n"  # CRLF virtuale: il primo delimitatore può stare a inizio body
        self._state = _PREAMBLE
        self._sink: Sink | None = None
        self._parts = 0

    @property
    def done(self) -> bool:
        return self._state == _DONE

    def feed(self, data: bytes) -> None:
        if self._state == _DONE or not data:
            return  # epilogo: ignorato
        self._buf = self._buf + data if self._buf else bytes(data)
        self._process()

    def finish(self) -> None:
        if self._state != _DONE:
            self.abort()
            raise MultipartError("body multipart terminato prima del delimitatore finale")

    def abort(self) -> None:
        sink, self._sink = self._sink, None
        if sink is not None:
            sink.abort()

    def _process(self) -> None:
        while True:
            state = self._state
            if state == _PREAMBLE:
                i = self._buf.find(self._delim)
                if i < 0:
                    if len(self._buf) > self._keep:
                        self._buf = self._buf[-self._keep :]
                    return
                self._buf = self._buf[i + len(self._delim) :]
                self._state = _AFTER_DELIM
            elif state == _AFTER_DELIM:
                if len(self._buf) < 2:
                    return
                two = self._buf[:2]
                if two == b"--":
                    self._state = _DONE
                    self._buf = b""
                    return
                if two != b"\r\n":
                    raise MultipartError("delimitatore non valido")
                self._buf = self._buf[2:]
                self._state = _HEADERS
            elif state == _HEADERS:
                if self._buf[:2] == b"\r\n":  # nessun header
                    blob, consumed = b"", 2
                else:
                    end = self._buf.find(b"\r\n\r\n")
                    if end < 0:
                        if len(self._buf) > self._max_header:
                            raise MultipartError("header di parte troppo grandi")
                        return
                    blob, consumed = self._buf[:end], end + 4
                if len(blob) > self._max_header:
                    raise MultipartError("header di parte troppo grandi")
                headers = _parse_headers(blob)
                self._buf = self._buf[consumed:]
                self._parts += 1
                if self._parts > self._max_parts:
                    raise MultipartError("troppe parti")
                self._sink = self._open_part(headers)
                self._state = _BODY
            else:  # _BODY
                assert self._sink is not None
                i = self._buf.find(self._delim)
                if i >= 0:
                    if i:
                        self._sink.write(memoryview(self._buf)[:i])
                    sink, self._sink = self._sink, None
                    self._buf = self._buf[i + len(self._delim) :]
                    self._state = _AFTER_DELIM
                    sink.close()
                    continue
                n = len(self._buf) - self._keep
                if n > 0:
                    self._sink.write(memoryview(self._buf)[:n])
                    self._buf = self._buf[n:]
                return
