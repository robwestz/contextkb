# -*- coding: utf-8 -*-
"""
Grindens tester (fas 1a i docs/FORSLAG.md).

Syftestest för M1: inget som policyn stoppar och ingen hemlighet skrivs till disk, även vid fel.
Kontrollen är en bytesökning i varje fil under datamappen, så att inget lager kan gömma en läcka.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List
from unittest import mock

from context_kb import (
    CapturePolicy,
    CaptureRule,
    ContextEngine,
    ContextEngineConfig,
    ContextSourceType,
    EventKind,
    RawContextEvent,
    RuleAction,
)
from context_kb.models import utc_now
from context_kb.policy import _LEGACY_REDACTION_PATTERNS, redact_url


def files_containing(root: str, needle: str) -> List[str]:
    """Namn på varje fil under ``root`` (databas, WAL, minnesfiler, shards) som innehåller ``needle``."""
    raw = needle.encode("utf-8")
    hits: List[str] = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            if path.name.endswith("-shm"):  # delat minnesindex utan innehåll, kan vara låst på Windows
                continue
            raise
        if raw in data:
            hits.append(path.name)
    return hits


class GateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = ContextEngine(
            db_path=str(Path(self.tmp.name) / "ctx.sqlite3"),
            memory_dir=str(Path(self.tmp.name) / "memory"),
        )

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def browser_event(self, **overrides) -> RawContextEvent:
        base = dict(
            source_type=ContextSourceType.BROWSER,
            kind=EventKind.URL_VISIT,
            app_name="chrome",
            window_title="Sida",
            url="https://github.com/acme/repo",
            content="besöker sida",
            workspace="proj",
        )
        base.update(overrides)
        return RawContextEvent(**base)


class TestGateFailsClosed(GateTestCase):
    def test_broken_rule_rejects_event_and_writes_nothing(self) -> None:
        """En regel som inte går att tolka ger avslag. Inkognitohändelsen når aldrig disk."""
        # Kringgår valideringen för att efterlikna en handredigerad eller äldre policy.
        self.engine.policy.rules.append(
            CaptureRule(rule_id="aaa_broken", name="Trasig", priority=1, url_pattern="(")
        )
        res = self.engine.ingest_sync(
            self.browser_event(
                app_name="chrome_canary",
                is_incognito=True,
                window_title="Privat CANARYBROKEN1 flik",
                url="https://github.com/acme/secretrepo?x=CANARYBROKEN1",
                content="CANARYBROKEN1 Bearer abcdefghijklmnop1234567890",
            )
        )
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejection_reason, "rule_error:aaa_broken")
        self.assertEqual(res.steps_executed, ["GateStep"])
        self.assertEqual(files_containing(self.tmp.name, "CANARYBROKEN1"), [])
        self.assertEqual(files_containing(self.tmp.name, "abcdefghijklmnop1234567890"), [])

    def test_disabled_broken_rule_does_not_block(self) -> None:
        """Stängs den trasiga regeln av fungerar fångsten igen."""
        self.engine.policy.rules.append(
            CaptureRule(rule_id="aaa_broken", name="Trasig", priority=1, url_pattern="(", enabled=False)
        )
        self.assertTrue(self.engine.ingest_sync(self.browser_event()).accepted)

    def test_exception_in_gate_rejects_event(self) -> None:
        """Kastar maskeringen avvisas händelsen, och inget steg efter grinden körs."""
        with mock.patch.object(CapturePolicy, "redact_event", side_effect=RuntimeError("boom")):
            res = self.engine.ingest_sync(self.browser_event(content="CANARYGATEERR1 hemligt"))
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejection_reason, "step_error:GateStep")
        self.assertEqual(res.steps_executed, [])
        self.assertEqual(files_containing(self.tmp.name, "CANARYGATEERR1"), [])

    def test_failed_save_builds_nothing_on_top(self) -> None:
        """Går händelsen inte att spara skapas varken episod eller nod."""
        with mock.patch.object(type(self.engine.store), "save_event", side_effect=RuntimeError("disk")):
            res = self.engine.ingest_sync(self.browser_event(content="CANARYSAVEERR1"))
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejection_reason, "step_error:PersistEventStep")
        stats = self.engine.store.get_stats()
        self.assertEqual((stats["events"], stats["episodes"], stats["knowledge_nodes"]), (0, 0, 0))
        self.assertEqual(files_containing(self.tmp.name, "CANARYSAVEERR1"), [])

    def test_purge_refuses_to_run_on_broken_rule(self) -> None:
        """En trasig regel får aldrig leda till att lagrad data raderas."""
        self.assertTrue(self.engine.ingest_sync(self.browser_event()).accepted)
        self.engine.policy.rules.append(
            CaptureRule(rule_id="aaa_broken", name="Trasig", priority=1, url_pattern="(")
        )
        with self.assertRaises(ValueError):
            self.engine.purge_matching_policy()
        self.assertEqual(self.engine.store.get_stats()["events"], 1)


class TestRuleValidation(GateTestCase):
    def test_invalid_rule_is_refused_and_policy_unchanged(self) -> None:
        before = [r.rule_id for r in self.engine.policy.rules]
        with self.assertRaises(ValueError):
            self.engine.add_capture_rule(CaptureRule(rule_id="bad", name="Trasig", url_pattern="("))
        self.assertEqual([r.rule_id for r in self.engine.policy.rules], before)
        self.assertEqual(CaptureRule(rule_id="bad", name="x", title_pattern="[").validate_patterns()[0][:13], "title_pattern")

    def test_ui_schema_reports_pattern_errors(self) -> None:
        self.engine.policy.rules.append(CaptureRule(rule_id="aaa_broken", name="Trasig", url_pattern="("))
        rules = {r["rule_id"]: r for r in self.engine.policy.to_ui_schema()["rules"]}
        self.assertTrue(rules["aaa_broken"]["pattern_errors"])
        self.assertEqual(rules["rule_all_incognito"]["pattern_errors"], [])


class TestRedactionCoversEveryField(GateTestCase):
    CANARIES = [
        "CANARYPASS1",
        "CANARYURL123456",
        "CANARYFRAG12345",
        "CANARYJWTAAAA",
        "CANARYAWS0000001",
        "CANARYGHP0123456789",
        "CANARYSK0123456789",
        "CANARYTAG12345",
        "CANARYMETA99999",
        "CANARYNEST12345",
        "CANARYPROFILE12",
    ]

    def test_secret_in_any_field_never_reaches_disk(self) -> None:
        res = self.engine.ingest_sync(
            self.browser_event(
                window_title="Deploy eyJhbGciOiJIUzI1NiJ9.CANARYJWTAAAA.CANARYJWTBBBB",
                url=(
                    "https://user:CANARYPASS1@example.com/reset?token=CANARYURL123456"
                    "&q=github+trending+repos#access_token=CANARYFRAG12345"
                ),
                content="AKIACANARYAWS0000001 och ghp_CANARYGHP0123456789abcdef samt sk-CANARYSK0123456789abcd",
                profile_name="Work token=CANARYPROFILE12",
                tags=["token=CANARYTAG12345", "deploy"],
                metadata={"auth": "CANARYMETA99999", "nested": {"note": "password: CANARYNEST12345"}},
            )
        )
        self.assertTrue(res.accepted)
        for canary in self.CANARIES:
            self.assertEqual(files_containing(self.tmp.name, canary), [], canary)

        stored = self.engine.store.get_all_events()[-1]
        self.assertIn("[REDACTED:userinfo]@example.com", stored.url)
        self.assertIn("token=[REDACTED:url_param]", stored.url)
        self.assertIn("q=github+trending+repos", stored.url)  # ofarliga parametrar lämnas orörda
        self.assertEqual(stored.metadata["auth"], "[REDACTED:metadata_secret]")
        self.assertIn("deploy", stored.tags)

    def test_redact_url_keeps_structure(self) -> None:
        url, hits = redact_url("https://example.com/a/b?keyword=sqlite&page=2")
        self.assertEqual((url, hits), ("https://example.com/a/b?keyword=sqlite&page=2", []))
        signed, hits = redact_url(
            "https://bucket.s3.amazonaws.com/f.pdf?X-Amz-Signature=abc123&X-Amz-Date=20261129"
            "&blob=a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2"
        )
        self.assertIn("X-Amz-Signature=[REDACTED:url_param]", signed)
        self.assertIn("X-Amz-Date=20261129", signed)
        self.assertIn("blob=[REDACTED:url_opaque]", signed)

    def test_duplicate_with_secret_is_deduplicated(self) -> None:
        """Dubblettkontrollen jämför maskerad text mot lagrad maskerad text."""
        t0 = utc_now()
        first = self.engine.ingest_sync(self.browser_event(timestamp=t0, content="deploy token=CANARYDEDUP123"))
        second = self.engine.ingest_sync(
            self.browser_event(timestamp=t0 + timedelta(seconds=1), content="deploy token=CANARYDEDUP123")
        )
        self.assertTrue(first.accepted)
        self.assertTrue(second.deduplicated)

    def test_redact_only_rule_masks_when_global_masking_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = ContextEngine(
                db_path=str(Path(tmp) / "ctx.sqlite3"),
                memory_dir=str(Path(tmp) / "memory"),
                config=ContextEngineConfig(redact_secrets_by_default=False),
            )
            try:
                engine.add_capture_rule(
                    CaptureRule(rule_id="mask_term", name="Maskera terminal", action=RuleAction.REDACT_ONLY, app_pattern="^powershell$")
                )
                engine.ingest_sync(
                    RawContextEvent(source_type=ContextSourceType.TERMINAL, kind=EventKind.NOTE, app_name="powershell", content="token=CANARYMASKED12")
                )
                engine.ingest_sync(
                    RawContextEvent(source_type=ContextSourceType.TERMINAL, kind=EventKind.NOTE, app_name="cmd", content="token=CANARYOPEN1234")
                )
                self.assertEqual(files_containing(tmp, "CANARYMASKED12"), [])
                self.assertTrue(files_containing(tmp, "CANARYOPEN1234"))
            finally:
                engine.close()


class TestSensitiveRules(GateTestCase):
    def reason(self, **overrides):
        res = self.engine.ingest_sync(self.browser_event(**overrides))
        return res.accepted, res.rejection_reason

    def test_substring_no_longer_blocks_ordinary_pages(self) -> None:
        self.assertEqual(self.reason(window_title="Baseball scores - Google Chrome", url="https://espn.com/mlb"), (True, None))
        self.assertEqual(
            self.reason(window_title="usebruno/bruno: API client", url="https://github.com/usebruno/bruno"), (True, None)
        )

    def test_bank_and_password_manager_are_blocked_by_domain_title_and_app(self) -> None:
        self.assertEqual(
            self.reason(window_title="Logga in", url="https://online.swedbank.se/app/ib/logga-in"),
            (False, "rule_sensitive_domains"),
        )
        self.assertEqual(self.reason(window_title="SEB - Internetbanken", url=None), (False, "rule_sensitive_titles"))
        self.assertEqual(self.reason(app_name="bitwarden", window_title="Valv", url=None), (False, "rule_sensitive_apps"))

    def test_legacy_policy_is_upgraded_once(self) -> None:
        legacy = CapturePolicy(
            rules=[CaptureRule(rule_id="rule_sensitive_apps_and_banks", name="Gammal", enabled=False, title_pattern="(seb)")],
            redaction_patterns=dict(_LEGACY_REDACTION_PATTERNS),
        )
        self.assertTrue(legacy.upgrade_defaults())
        ids = {r.rule_id: r.enabled for r in legacy.rules}
        self.assertNotIn("rule_sensitive_apps_and_banks", ids)
        self.assertEqual(
            {k: v for k, v in ids.items() if k.startswith("rule_sensitive_")},
            {"rule_sensitive_apps": False, "rule_sensitive_titles": False, "rule_sensitive_domains": False},
        )
        self.assertEqual(legacy.redaction_patterns, {})
        self.assertFalse(legacy.upgrade_defaults())


class TestTimestamps(unittest.TestCase):
    def test_timestamps_are_stored_as_utc(self) -> None:
        naive = RawContextEvent(
            source_type=ContextSourceType.SYSTEM, kind=EventKind.NOTE, app_name="x", timestamp=datetime(2026, 1, 1, 12, 0)
        )
        self.assertEqual(naive.timestamp, datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc))
        offset = RawContextEvent(
            source_type=ContextSourceType.SYSTEM,
            kind=EventKind.NOTE,
            app_name="x",
            timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=1))),
        )
        self.assertEqual(offset.timestamp.utcoffset(), timedelta(0))
        self.assertEqual(offset.timestamp.hour, 11)


if __name__ == "__main__":
    unittest.main()
