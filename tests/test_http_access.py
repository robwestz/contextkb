# -*- coding: utf-8 -*-
"""
Åtkomsttester för HTTP-bryggan (fas 1b i docs/FORSLAG.md).

Syftestest: anrop utan token eller från en webbsida avvisas, och ingenting ändras av dem.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from context_kb import ContextEngine, ContextSourceType, EventKind, RawContextEvent, create_http_server

WEB_ORIGIN = "https://evil.example"
EXT_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"


class HttpAccessTestCase(unittest.TestCase):
    allowed_origins = None

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = ContextEngine(
            db_path=str(Path(self.tmp.name) / "ctx.sqlite3"),
            memory_dir=str(Path(self.tmp.name) / "memory"),
        )
        self.engine.ingest_sync(
            RawContextEvent(
                source_type=ContextSourceType.BROWSER,
                kind=EventKind.REPO_EXPLORE,
                app_name="chrome",
                url="https://github.com/acme/hemligt",
                content="hemligt projekt",
            )
        )
        self.token = self.engine.api_token()
        self.srv = create_http_server(self.engine, host="127.0.0.1", port=0, allowed_origins=self.allowed_origins)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.engine.close()
        self.tmp.cleanup()

    def call(
        self,
        path: str,
        *,
        method: str = "GET",
        body: Optional[Dict[str, Any]] = None,
        token: Optional[str] = None,
        origin: Optional[str] = None,
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        headers: Dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if origin:
            headers["Origin"] = origin
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers), json.loads(raw) if raw else {}
        except urllib.error.HTTPError as err:
            raw = err.read()
            return err.code, dict(err.headers), json.loads(raw) if raw else {}


class TestTokenRequired(HttpAccessTestCase):
    def test_requests_without_token_are_refused(self) -> None:
        for path in ("/status", "/policy", "/modes", "/kb/top", "/kb/search?q=hemligt"):
            status, _, payload = self.call(path)
            self.assertEqual(status, 401, path)
            self.assertNotIn("nodes", payload)
        status, _, _ = self.call("/ingest", method="POST", body={"source_type": "browser", "kind": "note", "app_name": "x"})
        self.assertEqual(status, 401)
        self.assertEqual(self.call("/kb/top", token="fel-token")[0], 401)

    def test_unauthenticated_call_cannot_change_policy(self) -> None:
        status, _, _ = self.call("/policy/toggle", method="POST", body={"rule_id": "rule_all_incognito", "enabled": False})
        self.assertEqual(status, 401)
        self.assertTrue(next(r for r in self.engine.policy.rules if r.rule_id == "rule_all_incognito").enabled)

    def test_token_gives_access(self) -> None:
        status, _, payload = self.call("/kb/top", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["nodes"]), 1)

    def test_health_is_open_but_reveals_nothing(self) -> None:
        status, _, payload = self.call("/health")
        self.assertEqual((status, payload), (200, {"status": "healthy"}))
        self.assertIn("registry", self.call("/health", token=self.token)[2])

    def test_token_file_lives_next_to_database_and_is_stable(self) -> None:
        token_file = Path(self.tmp.name) / "api_token"
        self.assertEqual(token_file.read_text(encoding="utf-8"), self.token)
        other = ContextEngine(db_path=str(Path(self.tmp.name) / "ctx.sqlite3"), memory_dir=str(Path(self.tmp.name) / "memory"))
        try:
            self.assertEqual(other.api_token(), self.token)
        finally:
            other.close()


class TestOrigins(HttpAccessTestCase):
    def test_web_page_is_refused_even_with_token(self) -> None:
        for origin in (WEB_ORIGIN, "null", "http://localhost:3000"):
            status, headers, payload = self.call("/kb/top", token=self.token, origin=origin)
            self.assertEqual(status, 403, origin)
            self.assertNotIn("Access-Control-Allow-Origin", headers)
            self.assertNotIn("nodes", payload)
        status, _, _ = self.call(
            "/policy/toggle", method="POST", token=self.token, origin=WEB_ORIGIN, body={"rule_id": "rule_all_incognito", "enabled": False}
        )
        self.assertEqual(status, 403)
        self.assertTrue(next(r for r in self.engine.policy.rules if r.rule_id == "rule_all_incognito").enabled)

    def test_extension_with_token_is_allowed_and_origin_is_echoed(self) -> None:
        status, headers, _ = self.call("/kb/top", token=self.token, origin=EXT_ORIGIN)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), EXT_ORIGIN)
        self.assertEqual(self.call("/kb/top", origin=EXT_ORIGIN)[0], 401)  # ursprunget räcker aldrig ensamt

    def test_preflight(self) -> None:
        self.assertEqual(self.call("/ingest", method="OPTIONS", origin=WEB_ORIGIN)[0], 403)
        status, headers, _ = self.call("/ingest", method="OPTIONS", origin=EXT_ORIGIN)
        self.assertEqual(status, 204)
        self.assertIn("Authorization", headers.get("Access-Control-Allow-Headers", ""))

    def test_extension_can_ingest(self) -> None:
        status, _, payload = self.call(
            "/ingest",
            method="POST",
            token=self.token,
            origin=EXT_ORIGIN,
            body={"source_type": "browser", "kind": "url_visit", "app_name": "chrome_canary", "url": "https://example.com/a", "content": "a"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["accepted"])


class TestConfiguredAllowlist(HttpAccessTestCase):
    allowed_origins = [EXT_ORIGIN]

    def test_only_listed_origins_pass(self) -> None:
        self.assertEqual(self.call("/kb/top", token=self.token, origin=EXT_ORIGIN)[0], 200)
        self.assertEqual(self.call("/kb/top", token=self.token, origin="chrome-extension://annat")[0], 403)
        self.assertEqual(self.call("/kb/top", token=self.token)[0], 200)  # klient utanför webbläsaren


class TestBindingAndLocking(unittest.TestCase):
    def test_non_loopback_bind_requires_explicit_flag(self) -> None:
        engine = ContextEngine(db_path=":memory:")
        try:
            with self.assertRaises(ValueError):
                create_http_server(engine, host="0.0.0.0", port=0)
        finally:
            engine.close()

    def test_concurrent_ingest_shares_one_lock(self) -> None:
        """HTTP-tråden och watch-loopen skriver genom samma lås: inga fel, inga tappade händelser."""
        with tempfile.TemporaryDirectory() as tmp:
            engine = ContextEngine(db_path=str(Path(tmp) / "ctx.sqlite3"), memory_dir=str(Path(tmp) / "memory"))
            errors = []

            def worker(name: str) -> None:
                try:
                    for i in range(25):
                        res = engine.ingest_sync(
                            RawContextEvent(
                                session_id=name,
                                source_type=ContextSourceType.BROWSER,
                                kind=EventKind.REPO_EXPLORE,
                                app_name="chrome",
                                url=f"https://github.com/{name}/repo{i}",
                                content=f"{name} {i}",
                            )
                        )
                        if not res.accepted or res.errors:
                            errors.append((name, i, res.errors))
                except Exception as exc:  # noqa: BLE001
                    errors.append((name, repr(exc)))

            threads = [threading.Thread(target=worker, args=(n,)) for n in ("http", "watch")]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            try:
                self.assertEqual(errors, [])
                self.assertEqual(engine.store.get_stats()["events"], 50)
            finally:
                engine.close()


if __name__ == "__main__":
    unittest.main()
