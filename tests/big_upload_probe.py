"""Upload di un file grande generato al volo, in un processo separato, per misurare la RAM.

Uso: python -m tests.big_upload_probe <MiB>      (stampa un JSON con l'esito)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import resource
import sys
import time
import uuid
from pathlib import Path

from tests.asgi_client import (
    RunningApp,
    auth_headers,
    call,
    make_meta,
    make_settings,
    multipart_prefix,
    multipart_suffix,
    new_tmpdir,
)
from app.server import MemoraApp

CHUNK = 64 * 1024


async def main(mib: int) -> dict:
    total = mib * 1024 * 1024
    with new_tmpdir() as tmp:
        root = Path(tmp)
        app = MemoraApp(make_settings(root, max_upload_bytes=8 * 1024**3))
        runner = RunningApp(app)
        await runner.start()
        try:
            pool = os.urandom(16 * 1024 * 1024)
            sha = hashlib.sha256()
            lesson_id = str(uuid.uuid4())
            meta = json.dumps(make_meta(lesson_id, total)).encode()

            async def body():
                yield multipart_prefix(meta, filename=f"{lesson_id}.m4a")
                sent, off = 0, 0
                while sent < total:
                    n = min(CHUNK, total - sent)
                    block = pool[off : off + n]
                    off = (off + CHUNK) % (len(pool) - CHUNK)
                    sha.update(block)
                    sent += n
                    yield block
                    if sent % (64 * 1024 * 1024) == 0:
                        await asyncio.sleep(0)
                yield multipart_suffix()

            t0 = time.monotonic()
            resp = await call(
                app, "POST", "/api/v1/lessons", headers=auth_headers(lesson_id), body=body(), timeout=3600
            )
            seconds = time.monotonic() - t0
            out = resp.json()
            audio = root / "data" / "lessons" / lesson_id / "audio.m4a"
            return {
                "status": resp.status,
                "created": out.get("status"),
                "size_ok": audio.exists() and audio.stat().st_size == total,
                "sha_ok": out.get("sha256") == sha.hexdigest(),
                "maxrss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "seconds": round(seconds, 1),
                "mib": mib,
            }
        finally:
            await runner.stop()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main(int(sys.argv[1])))))
