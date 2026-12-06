"""Configurazione da variabili d'ambiente. Il server rifiuta di partire se il token non è sicuro."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

MIN_TOKEN_LENGTH = 32
MIN_UPLOAD_MAX_SECONDS = 1800  # >= 30 minuti: file grandi su rete lenta

# Frammenti che denotano un valore d'esempio copiato da documentazione / .env.example
_PLACEHOLDER_MARKERS = (
    "changeme",
    "change-me",
    "change_me",
    "cambiami",
    "incolla",
    "inserisci",
    "example",
    "esempio",
    "your_token",
    "your-token",
    "token_here",
    "token-here",
    "placeholder",
    "password",
    "secret",
)

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class ConfigError(Exception):
    """Configurazione non valida: il server non deve partire."""


def validate_token(token: str) -> str:
    token = token.strip()
    if not token:
        raise ConfigError("MEMORA_API_TOKEN è vuoto. Generane uno con scripts/generate-token.sh.")
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"MEMORA_API_TOKEN è troppo corto ({len(token)} caratteri, minimo {MIN_TOKEN_LENGTH}). "
            "Generane uno con scripts/generate-token.sh."
        )
    if not all(0x21 <= ord(c) <= 0x7E for c in token):
        raise ConfigError(
            "MEMORA_API_TOKEN contiene spazi o caratteri non ASCII stampabili: "
            "usa solo caratteri visibili (il token viaggia in un header HTTP)."
        )
    lowered = token.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        raise ConfigError(
            "MEMORA_API_TOKEN sembra un valore d'esempio. Genera un token vero con scripts/generate-token.sh."
        )
    if len(set(token)) < 10:
        raise ConfigError("MEMORA_API_TOKEN ha troppo poca variabilità: generane uno casuale.")
    return token


def read_token(env: Mapping[str, str]) -> str:
    direct = env.get("MEMORA_API_TOKEN")
    file_path = env.get("MEMORA_API_TOKEN_FILE")
    if direct and file_path:
        raise ConfigError("Imposta MEMORA_API_TOKEN oppure MEMORA_API_TOKEN_FILE, non entrambi.")
    if file_path:
        try:
            raw = Path(file_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Impossibile leggere MEMORA_API_TOKEN_FILE: {exc.strerror or exc}") from exc
        return validate_token(raw)
    if direct is None:
        raise ConfigError("Manca MEMORA_API_TOKEN (o MEMORA_API_TOKEN_FILE).")
    return validate_token(direct)


_SIZE_RE = re.compile(r"^\s*(\d+)\s*([KMGT]?)(I?B?)?\s*$", re.IGNORECASE)
_SIZE_MULT = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def parse_size(name: str, value: str) -> int:
    m = _SIZE_RE.match(value)
    if not m:
        raise ConfigError(f"{name}: valore non valido ({value!r}). Esempi: 4294967296, 512MiB, 4GiB.")
    return int(m.group(1)) * _SIZE_MULT[m.group(2).upper()]


def _env_int(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name}: deve essere un intero.") from exc
    if value < minimum or (maximum is not None and value > maximum):
        raise ConfigError(f"{name}: fuori intervallo (minimo {minimum}).")
    return value


def _env_size(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = parse_size(name, raw)
    if value < minimum:
        raise ConfigError(f"{name}: minimo {minimum}.")
    return value


def parse_trusted_proxies(value: str) -> tuple[IPNetwork, ...]:
    nets: list[IPNetwork] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise ConfigError(f"MEMORA_TRUSTED_PROXIES: indirizzo/rete non valido ({item!r}).") from exc
    return tuple(nets)


def _ip_in(ip: str, nets: tuple[IPNetwork, ...]) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in nets if addr.version == net.version)


def resolve_client_ip(peer: str | None, forwarded_for: str | None, trusted: tuple[IPNetwork, ...]) -> str:
    """IP del client. X-Forwarded-For è considerato SOLO se il peer diretto è un proxy fidato."""
    if not peer:
        return "unknown"
    if not trusted or not _ip_in(peer, trusted) or not forwarded_for:
        return peer
    hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
    if not hops:
        return peer
    for hop in reversed(hops):
        try:
            addr = ipaddress.ip_address(hop)
        except ValueError:
            return peer
        if not _ip_in(str(addr), trusted):
            return str(addr)
    return hops[0]


@dataclass(frozen=True)
class Settings:
    api_token: str = field(repr=False)
    data_dir: Path = Path("/data")
    host: str = "0.0.0.0"
    port: int = 8080
    max_upload_bytes: int = 4 * 1024**3
    max_concurrent_uploads: int = 4
    max_metadata_bytes: int = 1024 * 1024
    min_free_bytes: int = 256 * 1024**2
    upload_idle_timeout_s: float = 300.0
    upload_max_seconds: float = 6 * 3600.0
    drain_limit_bytes: int = 64 * 1024**2
    drain_timeout_s: float = 10.0
    trusted_proxies: tuple[IPNetwork, ...] = ()
    auth_fail_limit: int = 10
    auth_fail_window_s: float = 60.0
    log_level: str = "INFO"
    reindex_on_start: str = "auto"  # auto | always | never
    tmp_max_age_s: float = 24 * 3600.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, require_token: bool = True) -> "Settings":
        env = os.environ if env is None else env
        if require_token:
            token = read_token(env)
        else:
            try:
                token = read_token(env)
            except ConfigError:
                token = ""
        reindex = (env.get("MEMORA_REINDEX_ON_START") or "auto").strip().lower()
        if reindex not in ("auto", "always", "never"):
            raise ConfigError("MEMORA_REINDEX_ON_START: valori ammessi auto, always, never.")
        log_level = (env.get("MEMORA_LOG_LEVEL") or "INFO").strip().upper()
        if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ConfigError("MEMORA_LOG_LEVEL: valori ammessi DEBUG, INFO, WARNING, ERROR.")
        return cls(
            api_token=token,
            data_dir=Path(env.get("MEMORA_DATA_DIR") or "/data"),
            host=env.get("MEMORA_HOST") or "0.0.0.0",
            port=_env_int(env, "MEMORA_PORT", 8080, 1024, 65535),
            max_upload_bytes=_env_size(env, "MEMORA_MAX_UPLOAD_BYTES", 4 * 1024**3, 1024),
            max_concurrent_uploads=_env_int(env, "MEMORA_MAX_CONCURRENT_UPLOADS", 4, 1, 64),
            max_metadata_bytes=_env_size(env, "MEMORA_MAX_METADATA_BYTES", 1024 * 1024, 1024),
            min_free_bytes=_env_size(env, "MEMORA_MIN_FREE_BYTES", 256 * 1024**2, 0),
            upload_idle_timeout_s=float(_env_int(env, "MEMORA_UPLOAD_IDLE_TIMEOUT_SECONDS", 300, 10)),
            upload_max_seconds=float(
                _env_int(env, "MEMORA_UPLOAD_MAX_SECONDS", 6 * 3600, MIN_UPLOAD_MAX_SECONDS)
            ),
            trusted_proxies=parse_trusted_proxies(env.get("MEMORA_TRUSTED_PROXIES", "")),
            auth_fail_limit=_env_int(env, "MEMORA_AUTH_FAIL_LIMIT", 10, 1),
            auth_fail_window_s=float(_env_int(env, "MEMORA_AUTH_FAIL_WINDOW_SECONDS", 60, 1)),
            log_level=log_level,
            reindex_on_start=reindex,
        )
