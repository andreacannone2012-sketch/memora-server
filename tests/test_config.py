import tempfile
import unittest
from pathlib import Path

from app.config import (
    ConfigError,
    Settings,
    parse_size,
    parse_trusted_proxies,
    resolve_client_ip,
    validate_token,
)
from app.ratelimit import AuthLimiter

GOOD = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"


class TokenTest(unittest.TestCase):
    def test_good_token(self):
        self.assertEqual(validate_token(GOOD + "\n"), GOOD)

    def test_rejects_missing_short_placeholder_lowentropy(self):
        for bad in ("", "corto", "x" * 40, "INCOLLA_QUI_IL_TOKEN_GENERATO_CON_scripts_generate-token.sh",
                    "changeme" + "Zq9" * 10, "spazi nel token " * 3, "è" * 40):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(ConfigError):
                    validate_token(bad)

    def test_env_and_file(self):
        self.assertEqual(Settings.from_env({"MEMORA_API_TOKEN": GOOD}).api_token, GOOD)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "token"
            p.write_text(GOOD + "\n")
            self.assertEqual(Settings.from_env({"MEMORA_API_TOKEN_FILE": str(p)}).api_token, GOOD)
            with self.assertRaises(ConfigError):  # ambiguo: entrambi
                Settings.from_env({"MEMORA_API_TOKEN": GOOD, "MEMORA_API_TOKEN_FILE": str(p)})
        with self.assertRaises(ConfigError):
            Settings.from_env({})
        with self.assertRaises(ConfigError):
            Settings.from_env({"MEMORA_API_TOKEN_FILE": "/non/esiste"})

    def test_token_not_in_repr(self):
        self.assertNotIn(GOOD, repr(Settings.from_env({"MEMORA_API_TOKEN": GOOD})))

    def test_limits_parsing(self):
        env = {"MEMORA_API_TOKEN": GOOD, "MEMORA_MAX_UPLOAD_BYTES": "2GiB", "MEMORA_MAX_CONCURRENT_UPLOADS": "2"}
        s = Settings.from_env(env)
        self.assertEqual((s.max_upload_bytes, s.max_concurrent_uploads), (2 * 1024**3, 2))
        self.assertEqual(Settings.from_env({"MEMORA_API_TOKEN": GOOD}).max_upload_bytes, 4 * 1024**3)
        self.assertEqual(parse_size("x", "512MiB"), 512 * 1024**2)
        with self.assertRaises(ConfigError):
            Settings.from_env({"MEMORA_API_TOKEN": GOOD, "MEMORA_UPLOAD_MAX_SECONDS": "60"})  # < 30 minuti
        with self.assertRaises(ConfigError):
            parse_size("x", "boh")


class ClientIpTest(unittest.TestCase):
    def test_forwarded_for_only_from_trusted_proxy(self):
        trusted = parse_trusted_proxies("172.16.0.0/12")
        self.assertEqual(resolve_client_ip("172.18.0.5", "203.0.113.9", trusted), "203.0.113.9")
        self.assertEqual(resolve_client_ip("172.18.0.5", "198.51.100.1, 203.0.113.9, 172.18.0.7", trusted), "203.0.113.9")
        # un client qualunque non può falsificare l'IP
        self.assertEqual(resolve_client_ip("8.8.8.8", "203.0.113.9", trusted), "8.8.8.8")
        self.assertEqual(resolve_client_ip("172.18.0.5", "non-un-ip", trusted), "172.18.0.5")
        self.assertEqual(resolve_client_ip("172.18.0.5", "203.0.113.9", ()), "172.18.0.5")


class LimiterTest(unittest.TestCase):
    def test_blocks_after_limit_and_recovers(self):
        now = [0.0]
        lim = AuthLimiter(3, 60, clock=lambda: now[0])
        for _ in range(3):
            self.assertFalse(lim.blocked("1.1.1.1"))
            lim.record_failure("1.1.1.1")
        self.assertTrue(lim.blocked("1.1.1.1"))
        self.assertFalse(lim.blocked("2.2.2.2"))
        self.assertGreaterEqual(lim.retry_after("1.1.1.1"), 1)
        now[0] = 61
        self.assertFalse(lim.blocked("1.1.1.1"))

    def test_bounded_memory(self):
        lim = AuthLimiter(3, 60, max_entries=5)
        for i in range(50):
            lim.record_failure(f"10.0.0.{i}")
        self.assertLessEqual(len(lim._failures), 5)


if __name__ == "__main__":
    unittest.main()
