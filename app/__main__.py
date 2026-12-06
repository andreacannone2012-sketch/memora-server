"""CLI: python -m app [serve|reindex|healthcheck|check-config]"""

from __future__ import annotations

import json
import os
import sys


def _tls_files() -> tuple[str | None, str | None]:
    """TLS opzionale: attivo solo se MEMORA_TLS_CERT e MEMORA_TLS_KEY sono impostati (entrambi)."""
    cert = os.environ.get("MEMORA_TLS_CERT", "").strip() or None
    key = os.environ.get("MEMORA_TLS_KEY", "").strip() or None
    if bool(cert) != bool(key):
        raise ValueError("MEMORA_TLS_CERT e MEMORA_TLS_KEY vanno impostati insieme")
    for path in (cert, key):
        if path and not os.path.isfile(path):
            raise ValueError(f"file TLS non trovato: {path}")
    return cert, key


def _serve() -> int:
    from .config import ConfigError, Settings
    from .logs import setup_logging

    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"CONFIGURAZIONE NON VALIDA: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    try:
        tls_cert, tls_key = _tls_files()
    except ValueError as exc:
        print(f"CONFIGURAZIONE NON VALIDA: {exc}", file=sys.stderr)
        return 2
    import uvicorn

    from .server import create_app

    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        http="h11",
        loop="asyncio",
        ws="none",
        lifespan="on",
        log_config=None,
        access_log=False,
        server_header=False,
        proxy_headers=False,  # gli X-Forwarded-* li gestiamo noi, solo da proxy fidati
        timeout_keep_alive=75,
        timeout_graceful_shutdown=30,
        ssl_certfile=tls_cert,
        ssl_keyfile=tls_key,
    )
    return 0


def _reindex() -> int:
    from .config import ConfigError, Settings
    from .db import Database
    from .logs import setup_logging
    from .storage import Storage

    try:
        settings = Settings.from_env(require_token=False)
    except ConfigError as exc:
        print(f"CONFIGURAZIONE NON VALIDA: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    storage = Storage(settings.data_dir)
    db = Database(storage.db_path)
    db.init()
    count = db.reindex(storage)
    print(json.dumps({"reindexed": count}))
    return 0


def _healthcheck() -> int:
    import ssl
    import urllib.request

    port = os.environ.get("MEMORA_PORT", "8080")
    tls = bool(os.environ.get("MEMORA_TLS_CERT", "").strip())
    ctx = None
    if tls:  # healthcheck locale su 127.0.0.1: il certificato non combacia con l'host, non è un controllo di fiducia
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    scheme = "https" if tls else "http"
    try:
        with urllib.request.urlopen(f"{scheme}://127.0.0.1:{port}/api/v1/health", timeout=4, context=ctx) as resp:  # noqa: S310
            ok = resp.status == 200 and json.loads(resp.read()).get("status") == "ok"
    except Exception:
        return 1
    return 0 if ok else 1


def _check_config() -> int:
    from .config import ConfigError, Settings

    try:
        Settings.from_env()
        _tls_files()
    except (ConfigError, ValueError) as exc:
        print(f"CONFIGURAZIONE NON VALIDA: {exc}", file=sys.stderr)
        return 2
    print("configurazione ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    command = args[0] if args else "serve"
    handlers = {
        "serve": _serve,
        "reindex": _reindex,
        "healthcheck": _healthcheck,
        "check-config": _check_config,
    }
    handler = handlers.get(command)
    if handler is None:
        print(f"Comando sconosciuto: {command}. Usa: {', '.join(handlers)}", file=sys.stderr)
        return 64
    return handler()


if __name__ == "__main__":
    sys.exit(main())
