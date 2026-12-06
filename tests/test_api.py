"""Test del contratto API. Numerazione = test obbligatori del prompt."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

from app.server import MemoraApp

from tests.asgi_client import (
    DISCONNECT,
    TOKEN,
    RunningApp,
    auth_headers,
    call,
    files_under,
    get_headers,
    make_meta,
    make_settings,
    multipart_prefix,
    multipart_suffix,
    new_tmpdir,
    sha256,
    split,
    upload,
)

LESSONS = "/api/v1/lessons"


def retriable(status: int) -> bool:
    """Regola del client Android: 5xx, 408, 429 -> riprova; ogni altro 4xx -> errore permanente."""
    return status >= 500 or status in (408, 429)


class ApiCase(unittest.IsolatedAsyncioTestCase):
    settings_overrides: dict = {}

    async def asyncSetUp(self):
        self._tmp = new_tmpdir()
        self.root = Path(self._tmp.name)
        await self.boot()

    async def boot(self):
        self.settings = make_settings(self.root, **self.settings_overrides)
        self.app = MemoraApp(self.settings)
        self.runner = RunningApp(self.app)
        await self.runner.start()
        self.data = self.settings.data_dir

    async def asyncTearDown(self):
        await self.runner.stop()
        self._tmp.cleanup()

    # helper
    def lesson_files(self, lesson_id):
        return sorted(os.listdir(self.data / "lessons" / lesson_id))

    def assert_nothing_stored(self):
        self.assertEqual(os.listdir(self.data / "lessons"), [])
        self.assertEqual(os.listdir(self.data / "tmp"), [])
        self.assertEqual(self.app.db.count(), 0)

    async def get_json(self, path, query=""):
        r = await call(self.app, "GET", path, headers=get_headers(), query=query)
        self.assertEqual(r.status, 200, r.body)
        return r.json()


class UpsertTests(ApiCase):
    async def test_01_create_then_update_metadata_only(self):
        audio = os.urandom(200_000)
        meta = make_meta(audio_size=len(audio))
        lid = meta["id"]

        r1 = await upload(self.app, meta, audio)
        self.assertEqual(r1.status, 201, r1.body)
        self.assertEqual(
            r1.json(),
            {"id": lid, "status": "created", "audioSizeBytes": len(audio), "sha256": sha256(audio)},
        )
        self.assertEqual(self.lesson_files(lid), ["audio.m4a", "metadata.json"])
        audio_path = self.data / "lessons" / lid / "audio.m4a"
        before = audio_path.stat()

        meta2 = {**meta, "title": "Titolo cambiato", "notes": "nuovi appunti", "bookmarks": []}
        r2 = await upload(self.app, meta2, audio)
        self.assertEqual(r2.status, 200, r2.body)
        self.assertEqual(r2.json()["status"], "updated")
        after = audio_path.stat()
        # audio NON riscritto: stesso inode, stessa mtime
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertEqual(audio_path.read_bytes(), audio)

        detail = await self.get_json(f"{LESSONS}/{lid}")
        self.assertEqual(detail["title"], "Titolo cambiato")
        self.assertEqual(detail["notes"], "nuovi appunti")
        self.assertEqual(detail["bookmarks"], [])
        self.assertEqual(json.loads((self.data / "lessons" / lid / "metadata.json").read_text())["lesson"]["title"], "Titolo cambiato")

        r3 = await upload(self.app, meta2, audio)
        self.assertEqual((r3.status, r3.json()["status"]), (200, "unchanged"))
        listing = await self.get_json(LESSONS)
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"][0]["title"], "Titolo cambiato")

    async def test_01b_different_audio_replaces_atomically(self):
        a1, a2 = os.urandom(50_000), os.urandom(60_000)
        meta = make_meta(audio_size=len(a1))
        await upload(self.app, meta, a1)
        r = await upload(self.app, {**meta, "audioSizeBytes": len(a2), "audioFileName": meta["id"] + ".mp3"}, a2, filename=meta["id"] + ".mp3", ctype="audio/mpeg")
        self.assertEqual((r.status, r.json()["status"]), (200, "updated"))
        self.assertEqual(self.lesson_files(meta["id"]), ["audio.mp3", "metadata.json"])
        got = await call(self.app, "GET", f"{LESSONS}/{meta['id']}/audio", headers=get_headers())
        self.assertEqual((got.body, got.headers["content-type"]), (a2, "audio/mpeg"))

    async def test_02_auth_and_idempotency_key(self):
        audio = b"x" * 1000
        meta = make_meta(audio_size=len(audio))
        r = await upload(self.app, meta, audio, token=None)
        self.assertEqual(r.status, 401)
        self.assertEqual(r.headers["www-authenticate"], 'Bearer realm="memora"')
        self.assertEqual((await upload(self.app, meta, audio, token="sbagliato" * 6)).status, 401)
        self.assertEqual((await upload(self.app, meta, audio, key=str(uuid.uuid4()))).status, 400)  # diverso da metadata.id
        self.assertEqual((await upload(self.app, meta, audio, key=None)).status, 400)  # assente
        self.assertEqual((await upload(self.app, meta, audio, key="non-un-uuid")).status, 400)
        self.assert_nothing_stored()
        self.assertEqual((await upload(self.app, meta, audio)).status, 201)

    async def test_03_chunked_without_content_length(self):
        audio = os.urandom(300_001)
        meta = make_meta(audio_size=len(audio))
        for i, (chunk, merge_last) in enumerate([(7, False), (1000, True), (65536, False)]):
            m = {**meta, "title": f"giro {i}"}
            r = await upload(self.app, m, audio, chunk_size=chunk, merge_last=merge_last)
            self.assertIn(r.status, (200, 201), r.body)
        self.assertEqual((self.data / "lessons" / meta["id"] / "audio.m4a").read_bytes(), audio)

    async def test_05_size_mismatch_leaves_nothing(self):
        for declared, real in ((1000, 900), (1000, 1100)):
            meta = make_meta(audio_size=declared)
            r = await upload(self.app, meta, os.urandom(real))
            self.assertEqual(r.status, 422, r.body)
        self.assert_nothing_stored()

    async def test_05b_interrupted_upload_leaves_nothing(self):
        audio = os.urandom(500_000)
        meta = make_meta(audio_size=len(audio))
        meta_json = json.dumps(meta).encode()
        body = multipart_prefix(meta_json, filename="a.m4a") + audio[:300_000]
        r = await call(self.app, "POST", LESSONS, headers=auth_headers(meta["id"]), body=split(body, 65536) + [DISCONNECT])
        self.assertEqual(r.status, 503)  # il client non la leggerà, ma è la risposta "riprova"
        self.assert_nothing_stored()
        self.assertEqual(self.app.active_ids, set())
        # e il reinvio successivo funziona
        self.assertEqual((await upload(self.app, meta, audio)).status, 201)

    async def test_05c_truncated_multipart_is_400_and_clean(self):
        meta = make_meta(audio_size=1000)
        body = multipart_prefix(json.dumps(meta).encode(), filename="a.m4a") + os.urandom(1000)  # senza chiusura
        r = await call(self.app, "POST", LESSONS, headers=auth_headers(meta["id"]), body=split(body, 4096))
        self.assertEqual(r.status, 400)
        self.assert_nothing_stored()

    async def test_07_malicious_filenames_are_never_paths(self):
        audio = os.urandom(5000)
        for name in (b"../../etc/passwd", b"evil\x00.m4a", b"..\\..\\win\\sys.mp3", b"/abs/olu/to.wav", b"a\r b\x01\x02.m4a"):
            with self.subTest(name=name):
                meta = make_meta(audio_size=len(audio))
                r = await upload(self.app, meta, audio, filename=name)
                self.assertEqual(r.status, 201, (name, r.body))
                names = self.lesson_files(meta["id"])
                self.assertEqual(len(names), 2, names)
                self.assertIn("metadata.json", names)
                audio_name = [n for n in names if n != "metadata.json"][0]
                self.assertRegex(audio_name, r"^audio\.(m4a|mp3|wav)$")
        self.assertFalse((self.root / "etc").exists())
        self.assertFalse((self.data / "etc").exists())
        allowed = ("data/lessons/", "data/memora.db", "data/.memora.lock")
        for f in files_under(self.root):
            self.assertTrue(f.startswith(allowed), f)

    async def test_07b_no_ext_in_filename_falls_back_on_metadata_then_content_type(self):
        audio = os.urandom(100)
        meta = make_meta(audio_size=len(audio), audioFileName="senza-estensione")
        r = await upload(self.app, meta, audio, filename="../../etc/passwd", ctype="audio/mpeg")
        self.assertEqual(r.status, 201)
        self.assertEqual(self.lesson_files(meta["id"]), ["audio.mp3", "metadata.json"])

    async def test_08_audio_range_requests(self):
        audio = os.urandom(300_000)
        meta = make_meta(audio_size=len(audio))
        await upload(self.app, meta, audio)
        url = f"{LESSONS}/{meta['id']}/audio"

        full = await call(self.app, "GET", url, headers=get_headers())
        self.assertEqual((full.status, full.body), (200, audio))
        self.assertEqual(full.headers["content-type"], "audio/mp4")
        self.assertEqual(full.headers["accept-ranges"], "bytes")
        self.assertEqual(full.headers["content-length"], str(len(audio)))

        r = await call(self.app, "GET", url, headers=get_headers(range="bytes=10-19"))
        self.assertEqual((r.status, r.body), (206, audio[10:20]))
        self.assertEqual(r.headers["content-range"], f"bytes 10-19/{len(audio)}")
        r = await call(self.app, "GET", url, headers=get_headers(range="bytes=-5"))
        self.assertEqual((r.status, r.body), (206, audio[-5:]))
        r = await call(self.app, "GET", url, headers=get_headers(range=f"bytes={len(audio) - 10}-"))
        self.assertEqual((r.status, r.body), (206, audio[-10:]))
        r = await call(self.app, "GET", url, headers=get_headers(range="bytes=100000-299999"))
        self.assertEqual((r.status, r.body), (206, audio[100000:]))
        r = await call(self.app, "GET", url, headers=get_headers(range=f"bytes={len(audio) + 5}-"))
        self.assertEqual(r.status, 416)
        self.assertEqual(r.headers["content-range"], f"bytes */{len(audio)}")
        # If-Range che non corrisponde -> file intero
        r = await call(self.app, "GET", url, headers=get_headers(range="bytes=0-9", **{"if-range": '"altro"'}))
        self.assertEqual((r.status, len(r.body)), (200, len(audio)))
        head = await call(self.app, "HEAD", url, headers=get_headers())
        self.assertEqual((head.status, head.body, head.headers["content-length"]), (200, b"", str(len(audio))))
        etag = full.headers["etag"]
        r = await call(self.app, "GET", url, headers=get_headers(**{"if-none-match": etag}))
        self.assertEqual(r.status, 304)
        # senza token niente audio
        self.assertEqual((await call(self.app, "GET", url)).status, 401)

    async def test_09_restart_cleans_tmp_and_resend_succeeds(self):
        audio = os.urandom(80_000)
        meta = make_meta(audio_size=len(audio))
        await self.runner.stop()
        # simula un crash a metà upload: orfani in /data/tmp e un audio senza metadata.json
        tmp = self.data / "tmp"
        (tmp / "orfano.part").write_bytes(b"x" * 1000)
        (tmp / "altro.part").write_bytes(b"y")
        stale = self.data / "lessons" / meta["id"]
        stale.mkdir(parents=True)
        (stale / "audio.m4a").write_bytes(b"troncato")
        await self.boot()
        self.assertEqual(os.listdir(self.data / "tmp"), [])
        r = await upload(self.app, meta, audio)
        self.assertEqual(r.status, 201, r.body)
        self.assertEqual((stale / "audio.m4a").read_bytes(), audio)
        self.assertEqual(self.lesson_files(meta["id"]), ["audio.m4a", "metadata.json"])

    async def test_09b_second_instance_on_same_volume_refuses_to_start(self):
        other = MemoraApp(make_settings(self.root))
        with self.assertRaises(RuntimeError):
            await RunningApp(other).start()

    async def test_09c_reindex_rebuilds_database_from_filesystem(self):
        audio = os.urandom(1000)
        metas = [make_meta(audio_size=len(audio), title=f"Lezione {i}", subject="Fisica") for i in range(3)]
        for m in metas:
            await upload(self.app, m, audio)
        await self.runner.stop()
        for f in self.data.glob("memora.db*"):
            f.unlink()
        await self.boot()  # db assente + lezioni su disco -> reindex automatico
        self.assertEqual((await self.get_json(LESSONS))["total"], 3)
        found = await self.get_json(LESSONS, "q=fisic")
        self.assertEqual(found["total"], 3)


class ValidationTests(ApiCase):
    async def test_metadata_validation(self):
        audio = b"a" * 10
        bad = [
            {"title": None},
            {"title": "x" * 301},
            {"subject": "x" * 121},
            {"notes": "x" * 100_001},
            {"bookmarks": [{"positionMs": 1, "createdAt": 1, "note": ""}] * 5001},
            {"bookmarks": "no"},
            {"createdAt": "ieri"},
            {"durationMs": -1},
            {"audioSizeBytes": True},
            {"id": "123"},
        ]
        for patch in bad:
            with self.subTest(patch=str(patch)[:60]):
                meta = make_meta(audio_size=len(audio))
                meta.update(patch)
                if "id" in patch:
                    r = await upload(self.app, meta, audio, key=str(uuid.uuid4()))
                else:
                    r = await upload(self.app, meta, audio)
                self.assertEqual(r.status, 400, r.body)
        ok = make_meta(audio_size=len(audio), subject="", notes="", bookmarks=[], title="x" * 300)
        self.assertEqual((await upload(self.app, ok, audio)).status, 201)
        self.assertEqual(os.listdir(self.data / "tmp"), [])

    async def test_audio_before_metadata_and_missing_parts(self):
        meta = make_meta(audio_size=3)
        b = "XYZ"
        body = (
            f"--{b}\r\n".encode() + b'Content-Disposition: form-data; name="audio"; filename="a.m4a"\r\nContent-Type: audio/mp4\r\n\r\nabc'
            + f"\r\n--{b}\r\n".encode() + b'Content-Disposition: form-data; name="metadata"\r\n\r\n' + json.dumps(meta).encode()
            + f"\r\n--{b}--\r\n".encode()
        )
        r = await call(self.app, "POST", LESSONS, headers=auth_headers(meta["id"], boundary=b), body=[body])
        self.assertEqual(r.status, 400)
        only_meta = f"--{b}\r\n".encode() + b'Content-Disposition: form-data; name="metadata"\r\n\r\n' + json.dumps(meta).encode() + f"\r\n--{b}--\r\n".encode()
        r = await call(self.app, "POST", LESSONS, headers=auth_headers(meta["id"], boundary=b), body=[only_meta])
        self.assertEqual(r.status, 400)
        self.assert_nothing_stored()

    async def test_unsupported_media_and_content_type(self):
        meta = make_meta(audio_size=3)
        self.assertEqual((await upload(self.app, meta, b"abc", ctype="text/plain", filename="x.txt")).status, 415)
        self.assertEqual((await upload(self.app, meta, b"abc", ctype="application/x-msdownload", filename="x.exe")).status, 415)
        # octet-stream con estensione ammessa: accettato (meglio che un errore permanente)
        self.assertEqual((await upload(self.app, meta, b"abc", ctype="application/octet-stream", filename="x.flac")).status, 201)
        r = await call(self.app, "POST", LESSONS, headers={**auth_headers(meta["id"]), "content-type": "application/json"}, body=b"{}")
        self.assertEqual(r.status, 415)
        r = await call(self.app, "POST", LESSONS, headers={**auth_headers(meta["id"]), "content-type": "multipart/form-data"}, body=b"x")
        self.assertEqual(r.status, 400)

    async def test_metadata_json_too_large(self):
        meta = make_meta(audio_size=3, notes="n" * 100_000)
        meta["bookmarks"] = [{"positionMs": i, "createdAt": 1, "note": "b" * 9_000} for i in range(120)]
        r = await upload(self.app, meta, b"abc")
        self.assertEqual(r.status, 413)
        self.assert_nothing_stored()

    async def test_routes_methods_and_404(self):
        self.assertEqual((await call(self.app, "GET", "/nope")).status, 404)
        self.assertEqual((await call(self.app, "DELETE", LESSONS, headers=get_headers())).status, 405)
        self.assertEqual((await call(self.app, "POST", "/api/v1/health")).status, 405)
        self.assertEqual((await call(self.app, "GET", f"{LESSONS}/non-uuid", headers=get_headers())).status, 404)
        self.assertEqual((await call(self.app, "GET", f"{LESSONS}/{uuid.uuid4()}", headers=get_headers())).status, 404)
        self.assertEqual((await call(self.app, "GET", f"{LESSONS}/{uuid.uuid4()}/audio", headers=get_headers())).status, 404)
        self.assertEqual((await call(self.app, "GET", LESSONS, headers=get_headers(), query="limit=0")).status, 400)

    async def test_health_is_public_and_minimal(self):
        r = await call(self.app, "GET", "/api/v1/health")
        self.assertEqual(r.status, 200)
        self.assertEqual(set(r.json()), {"status", "version"})
        self.assertEqual(r.json()["status"], "ok")
        for h in ("x-content-type-options", "x-frame-options", "referrer-policy", "content-security-policy"):
            self.assertIn(h, r.headers)
        self.assertNotIn("access-control-allow-origin", r.headers)


class ListingTests(ApiCase):
    async def test_search_and_pagination(self):
        audio = b"z" * 10
        titles = [("Analisi uno", "Matematica", "derivate"), ("Fisica due", "Fisica", "cinematica"), ("Analisi tre", "Matematica", "integrali")]
        for i, (t, s, n) in enumerate(titles):
            await upload(self.app, make_meta(audio_size=len(audio), title=t, subject=s, notes=n, createdAt=1000 + i), audio)
        data = await self.get_json(LESSONS)
        self.assertEqual([i["title"] for i in data["items"]], ["Analisi tre", "Fisica due", "Analisi uno"])  # più recente prima
        self.assertNotIn("notes", data["items"][0])
        self.assertEqual((await self.get_json(LESSONS, "q=matematica"))["total"], 2)
        self.assertEqual((await self.get_json(LESSONS, "q=integr"))["items"][0]["title"], "Analisi tre")
        self.assertEqual((await self.get_json(LESSONS, "q=cinematica+fisica"))["total"], 1)
        self.assertEqual((await self.get_json(LESSONS, 'q="%22*'))["total"], 0)  # niente iniezioni FTS
        page = await self.get_json(LESSONS, "limit=2&offset=2")
        self.assertEqual((page["total"], len(page["items"])), (3, 1))
        detail = await self.get_json(f"{LESSONS}/{data['items'][0]['id']}")
        self.assertEqual((detail["notes"], detail["transcriptStatus"], detail["summaryStatus"]), ("integrali", "none", "none"))


class TransientErrorMappingTests(ApiCase):
    """Test 6 e 10: condizioni transitorie -> mai 4xx (salvo 408/429)."""

    settings_overrides = {"max_concurrent_uploads": 2, "upload_idle_timeout_s": 0.4, "max_upload_bytes": 5_000_000}

    async def gated_upload(self, meta, audio, gate, started):
        prefix = multipart_prefix(json.dumps(meta).encode(), filename="a.m4a")

        async def body():
            yield prefix + audio[: len(audio) // 2]
            started.set()
            await gate.wait()
            yield audio[len(audio) // 2 :] + multipart_suffix()

        return await call(self.app, "POST", LESSONS, headers=auth_headers(meta["id"]), body=body())

    async def test_06_same_id_concurrent_gets_503_retry_after(self):
        audio = os.urandom(100_000)
        meta = make_meta(audio_size=len(audio))
        gate, started = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(self.gated_upload(meta, audio, gate, started))
        await asyncio.wait_for(started.wait(), 5)
        second = await upload(self.app, meta, audio)
        self.assertEqual(second.status, 503)
        self.assertEqual(second.headers["retry-after"], "5")
        self.assertNotEqual(second.status, 409)
        gate.set()
        self.assertEqual((await first).status, 201)
        self.assertEqual(self.app.active_ids, set())
        again = await upload(self.app, meta, audio)
        self.assertEqual((again.status, again.json()["status"]), (200, "unchanged"))

    async def test_10_status_mapping(self):
        audio = os.urandom(50_000)
        outcomes = {}

        # -- transitori: devono essere "riprova"
        # troppi upload simultanei
        g, s1, s2 = asyncio.Event(), asyncio.Event(), asyncio.Event()
        m1, m2 = make_meta(audio_size=len(audio)), make_meta(audio_size=len(audio))
        t1 = asyncio.create_task(self.gated_upload(m1, audio, g, s1))
        t2 = asyncio.create_task(self.gated_upload(m2, audio, g, s2))
        await asyncio.wait_for(asyncio.gather(s1.wait(), s2.wait()), 5)
        outcomes["too_many_uploads"] = (await upload(self.app, make_meta(audio_size=len(audio)), audio)).status
        g.set()
        await asyncio.gather(t1, t2)

        # upload fermo (idle timeout)
        stuck_meta = make_meta(audio_size=len(audio))

        async def stalled():
            yield multipart_prefix(json.dumps(stuck_meta).encode(), filename="a.m4a") + audio[:1000]
            await asyncio.sleep(30)
            yield b""

        outcomes["idle_timeout"] = (
            await call(self.app, "POST", LESSONS, headers=auth_headers(stuck_meta["id"]), body=stalled())
        ).status

        # connessione caduta
        dm = make_meta(audio_size=len(audio))
        body = multipart_prefix(json.dumps(dm).encode(), filename="a.m4a") + audio[:100]
        outcomes["disconnect"] = (
            await call(self.app, "POST", LESSONS, headers=auth_headers(dm["id"]), body=[body, DISCONNECT])
        ).status

        # troppi tentativi di autenticazione
        for _ in range(self.settings.auth_fail_limit):
            await call(self.app, "GET", LESSONS, headers=get_headers("x" * 40), client=("203.0.113.50", 1))
        outcomes["auth_rate_limited"] = (
            await call(self.app, "GET", LESSONS, headers=get_headers(), client=("203.0.113.50", 1))
        ).status

        for name, status in outcomes.items():
            self.assertTrue(retriable(status), f"{name}: {status} non è ritentabile dal client")
        self.assertEqual(outcomes["too_many_uploads"], 503)
        self.assertEqual(outcomes["idle_timeout"], 408)
        self.assertEqual(outcomes["auth_rate_limited"], 429)

        # -- permanenti: 4xx "veri"
        permanent = {
            "bad_token": (await upload(self.app, make_meta(audio_size=3), b"abc", token="no" * 20)).status,
            "bad_key": (await upload(self.app, make_meta(audio_size=3), b"abc", key="boh")).status,
            "too_big": (await upload(self.app, make_meta(audio_size=6_000_000), b"abc")).status,
            "bad_type": (await upload(self.app, make_meta(audio_size=3), b"abc", ctype="text/html", filename="a.html")).status,
            "size_mismatch": (await upload(self.app, make_meta(audio_size=10), b"abc")).status,
        }
        self.assertEqual(permanent, {"bad_token": 401, "bad_key": 400, "too_big": 413, "bad_type": 415, "size_mismatch": 422})
        for status in permanent.values():
            self.assertFalse(retriable(status))
        self.assertEqual(os.listdir(self.data / "tmp"), [])

    async def test_10b_disk_full_is_507(self):
        await self.runner.stop()
        self.settings_overrides = {"min_free_bytes": 1 << 60}
        await self.boot()
        meta = make_meta(audio_size=1000)
        r = await upload(self.app, meta, os.urandom(1000))
        self.assertEqual(r.status, 507)
        self.assertTrue(retriable(r.status))
        self.assert_nothing_stored()


class ProxyAndRateLimitTests(ApiCase):
    settings_overrides = {"auth_fail_limit": 3}

    async def test_failures_are_counted_per_ip_and_do_not_lock_others(self):
        for _ in range(3):
            self.assertEqual((await call(self.app, "GET", LESSONS, headers=get_headers("w" * 40), client=("198.51.100.7", 1))).status, 401)
        r = await call(self.app, "GET", LESSONS, headers=get_headers(), client=("198.51.100.7", 1))
        self.assertEqual(r.status, 429)
        self.assertIn("retry-after", r.headers)
        ok = await call(self.app, "GET", LESSONS, headers=get_headers(), client=("198.51.100.8", 1))
        self.assertEqual(ok.status, 200)

    async def test_spoofed_forwarded_for_is_ignored_without_trusted_proxy(self):
        for i in range(3):
            await call(self.app, "GET", LESSONS, headers=get_headers("w" * 40, **{"x-forwarded-for": f"9.9.9.{i}"}), client=("198.51.100.9", 1))
        r = await call(self.app, "GET", LESSONS, headers=get_headers(**{"x-forwarded-for": "1.2.3.4"}), client=("198.51.100.9", 1))
        self.assertEqual(r.status, 429)


class BigUploadTests(unittest.TestCase):
    def test_04_one_gib_streams_in_constant_memory(self):
        mib = int(os.environ.get("MEMORA_TEST_BIG_MIB", "1024"))
        free = shutil.disk_usage(os.environ.get("MEMORA_TEST_TMPDIR") or "/tmp").free
        if free < (mib + 512) * 1024 * 1024:
            self.skipTest(f"servono ~{mib + 512} MiB liberi per il test grande")
        repo = Path(__file__).resolve().parent.parent
        out = subprocess.run(
            [sys.executable, "-m", "tests.big_upload_probe", str(mib)],
            cwd=repo, capture_output=True, text=True, timeout=1800,
        )  # fmt: skip
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        res = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual((res["status"], res["created"], res["size_ok"], res["sha_ok"]), (201, "created", True, True))
        self.assertLess(res["maxrss_kib"], 150 * 1024, f"RAM di picco troppo alta: {res['maxrss_kib'] // 1024} MiB")


if __name__ == "__main__":
    unittest.main()
