"""Eccezioni condivise tra i moduli."""

from __future__ import annotations


class ApiError(Exception):
    """Errore da tradurre in una risposta HTTP JSON.

    La scelta dello status è parte del contratto con il client Android:
    5xx / 408 / 429 -> il client riprova; ogni altro 4xx -> errore permanente.
    """

    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        self.detail = detail
        self.headers = headers or {}


class ClientDisconnected(Exception):
    """Il client ha chiuso la connessione prima della fine del body."""
