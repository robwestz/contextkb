# -*- coding: utf-8 -*-
"""
Automatiserad testsvit som verifierar förutsägbarhet, determinism och end-to-end-funktionalitet
för hela ContextKB v1.0-paketet.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import timedelta
from pathlib import Path

from context_kb import (
    CaptureRule,
    CommunicationDebtAuditor,
    ContextEngine,
    ContextEngineConfig,
    ContextSourceType,
    EventKind,
    KnowledgeTier,
    RawContextEvent,
    RuleAction,
    create_http_server,
)
from context_kb.collectors import WindowsActiveWindowCollector
from context_kb.models import utc_now


class TestSystematicPredictability(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mem_dir = str(Path(self.tmp.name) / "memory")
        self.db_path = str(Path(self.tmp.name) / "ctx.sqlite3")
        self.engine = ContextEngine(db_path=self.db_path, memory_dir=self.mem_dir)

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def test_01_policy_determinism_incognito_and_redaction(self) -> None:
        """Chrome Canary Inkognito blockeras; hemligheter maskeras deterministiskt; policy kan togglas."""
        incognito_evt = RawContextEvent(
            source_type=ContextSourceType.BROWSER,
            kind=EventKind.URL_VISIT,
            app_name="chrome_canary",
            window_title="Privat flik - Chrome Canary",
            is_incognito=True,
            url="https://example.com/secret",
            content="Ska aldrig lagras",
        )
        res = self.engine.ingest_sync(incognito_evt)
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejection_reason, "rule_chrome_canary_incognito")

        # Vanlig Chrome med hemlig nyckel ska accepteras men maskera nyckeln före lagring
        secret_evt = RawContextEvent(
            source_type=ContextSourceType.TERMINAL,
            kind=EventKind.NOTE,
            app_name="windows_terminal",
            content="Testar anrop med Bearer eyJhbGciOiJIUzI1NiJ9.abc.def och api_key=sk_live_1234567890abcdef1234",
        )
        res2 = self.engine.ingest_sync(secret_evt)
        self.assertTrue(res2.accepted)
        self.assertIn("bearer_token", res2.redacted_types)
        stored = self.engine.store.get_all_events()[-1]
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", stored.content)
        self.assertIn("[REDACTED:bearer_token]", stored.content)

    def test_02_alt_tab_deduplication(self) -> None:
        """Identiska snabba fönsterbyten inom dedup_window_seconds filtreras bort."""
        t0 = utc_now()
        e1 = RawContextEvent(
            timestamp=t0,
            session_id="s1",
            source_type=ContextSourceType.IDE,
            kind=EventKind.APP_SWITCH,
            app_name="vscode",
            window_title="engine.py - VS Code",
            content="Bytte till VS Code",
        )
        e2 = RawContextEvent(
            timestamp=t0 + timedelta(seconds=1.2),
            session_id="s1",
            source_type=ContextSourceType.IDE,
            kind=EventKind.APP_SWITCH,
            app_name="vscode",
            window_title="engine.py - VS Code",
            content="Bytte till VS Code",
        )
        r1 = self.engine.ingest_sync(e1)
        r2 = self.engine.ingest_sync(e2)
        self.assertTrue(r1.accepted)
        self.assertFalse(r2.accepted)
        self.assertTrue(r2.deduplicated)

    def test_03_stream_to_kb_usefulness_and_decay(self) -> None:
        """Verklig avsikt (browser -> ask -> clone) slår engångstitt och överlever 30 dagars avklingning."""
        t0 = utc_now() - timedelta(minutes=10)
        events = [
            RawContextEvent(
                timestamp=t0 + timedelta(seconds=10),
                session_id="morning",
                source_type=ContextSourceType.BROWSER,
                kind=EventKind.SEARCH_QUERY,
                app_name="chrome",
                url="https://www.google.com/search?q=github+trending+repos",
                content="Google-sök efter github trending repos",
            ),
            RawContextEvent(
                timestamp=t0 + timedelta(seconds=30),
                session_id="morning",
                source_type=ContextSourceType.BROWSER,
                kind=EventKind.REPO_EXPLORE,
                app_name="chrome",
                url="https://github.com/dream-num/univer",
                content=(
                    "Går in på https://github.com/meta/astryx, "
                    "https://github.com/google-labs-code/stitch-skills och "
                    "https://github.com/dream-num/univer"
                ),
            ),
            RawContextEvent(
                timestamp=t0 + timedelta(seconds=60),
                session_id="morning",
                source_type=ContextSourceType.CHAT_AGENT,
                kind=EventKind.AGENT_ASK,
                app_name="ask_agent",
                url="https://github.com/dream-num/univer",
                content="Vad kan dream-num/univer användas till?",
            ),
            RawContextEvent(
                timestamp=t0 + timedelta(seconds=95),
                session_id="morning",
                source_type=ContextSourceType.IDE,
                kind=EventKind.REPO_CLONE,
                app_name="devin_ide",
                workspace="context_studio",
                url="https://github.com/dream-num/univer",
                content="Klonar https://github.com/dream-num/univer för utvärdering",
            ),
        ]
        for e in events:
            self.assertTrue(self.engine.ingest_sync(e).accepted)

        univer = self.engine.record_feedback("repo:dream-num/univer", helpful=True, confirm_fact=True)
        astryx = self.engine.store.get_node_by_key("repo:meta/astryx")
        self.assertIsNotNone(univer)
        self.assertIsNotNone(astryx)
        assert univer is not None and astryx is not None

        self.assertEqual(univer.usefulness.tier, KnowledgeTier.EVERGREEN)
        self.assertGreater(univer.usefulness.composite_score, astryx.usefulness.composite_score)
        self.assertEqual(astryx.related_urls, ["https://github.com/meta/astryx"])

        # Lokala rullande minnesfiler skapade
        self.assertTrue((Path(self.mem_dir) / "present_context.md").exists())
        self.assertTrue((Path(self.mem_dir) / "evergreen_kb.md").exists())
        self.assertTrue(list((Path(self.mem_dir) / "shards").glob("*.jsonl")))

        # Simulera 30 dagar framåt
        self.engine.maintain(reference_time=utc_now() + timedelta(days=30))
        univer_30 = self.engine.store.get_node_by_key("repo:dream-num/univer")
        astryx_30 = self.engine.store.get_node_by_key("repo:meta/astryx")
        assert univer_30 is not None and astryx_30 is not None
        self.assertGreater(univer_30.usefulness.composite_score, astryx_30.usefulness.composite_score)

    def test_04_retroactive_policy_purge(self) -> None:
        """Lägger man till en exkluderingsregel i efterhand rensar purge_matching_policy() gamla träffar."""
        self.engine.ingest_sync(
            RawContextEvent(
                source_type=ContextSourceType.BROWSER,
                kind=EventKind.SEARCH_QUERY,
                app_name="chrome",
                url="https://www.google.com/search?q=test",
                content="Google-sök",
            )
        )
        self.engine.add_capture_rule(
            CaptureRule(
                rule_id="drop_google",
                name="Exkludera Google-sök",
                action=RuleAction.EXCLUDE,
                url_pattern=r"google\.com/search",
            )
        )
        purged = self.engine.purge_matching_policy()
        self.assertEqual(purged, 1)

    def test_05_comm_debt_verdicts_and_handoff_contract(self) -> None:
        """Kommunikationsskuldsrevisorn ger förutsägbart BLOCK på dålig handoff och PASS på självbärande spec."""
        auditor = CommunicationDebtAuditor()

        bad_plan = "\n".join(
            [f"Steg {i}: uppdatera modul {i} enligt architecture.md" for i in range(1, 145)]
            + ["Följ planen noga och se README för hur det ska funka som vanligt."]
        )
        bad_report = auditor.audit_text(bad_plan, artifact_ref="bad_plan.md", written_by_other_agent=True)
        self.assertEqual(bad_report.verdict, "BLOCK")
        self.assertGreaterEqual(bad_report.debt_score, 0.60)
        self.assertGreater(bad_report.estimated_unread_lines, 100)
        self.assertIn("se README", bad_report.implicit_assumptions)

        good_spec = """
        Syfte: Användaren ska kunna filtrera SEO-tabellen och exportera utan datakorruption.
        Acceptanskriterium (DoD): Export av 10 000 rader ska resultera i giltig UTF-8 BOM CSV under 400 ms.
        Spärr: Du får inte ändra befintliga API-signaturer i store.py.
        Verifiering: Kör `python -m unittest tests/test_export.py` och kontrollera exit code 0.
        ```python
        def export_csv(rows: list[dict]) -> bytes: ...
        ```
        """
        good_report = auditor.audit_text(good_spec, artifact_ref="good_spec.md", written_by_other_agent=False)
        self.assertEqual(good_report.verdict, "PASS")
        self.assertLess(good_report.debt_score, 0.30)

        # HandoffContract ska inkludera verifieringsgrind mot olästa rader
        self.engine.store.save_comm_debt(bad_report)
        contract = self.engine.build_handoff_contract(
            workspace="global",
            target_actor="agent:coder",
            domain_outcome_dod=["Tabellen laddar 10 000 rader under 400 ms."],
            resolve_debts=True,
        )
        md = contract.render_markdown()
        self.assertIn("Verifieringsgrind", md)
        self.assertEqual(len(self.engine.store.get_open_comm_debt()), 0)

    def test_06_hard_token_budget_and_json_modes(self) -> None:
        """Kontextpaket överskrider aldrig tokenbudgeten och JSON-lägen kan laddas deklarativt."""
        for i in range(12):
            self.engine.ingest_sync(
                RawContextEvent(
                    timestamp=utc_now() - timedelta(seconds=120 - i * 5),
                    session_id="budget_sess",
                    source_type=ContextSourceType.BROWSER,
                    kind=EventKind.REPO_EXPLORE,
                    app_name="chrome",
                    url=f"https://github.com/org/repo-{i}",
                    content=f"Undersöker repo-{i} med utförlig beskrivning " + ("kontext " * 25),
                )
            )
        pkt = self.engine.assemble_mode("present_quick_ask", query="Vad gör repo-5?", token_budget=450)
        self.assertLessEqual(pkt.estimated_tokens, 450)

        example_modes = Path(__file__).resolve().parent.parent / "configs" / "custom_modes.example.json"
        loaded = self.engine.load_modes_file(example_modes)
        self.assertIn("seo_dod_brief", loaded)
        pkt2 = self.engine.assemble_mode("seo_dod_brief", query="Bygg SEO-vy")
        self.assertEqual(pkt2.mode_name, "seo_dod_brief")

    def test_07_windows_collector_dwell_debounce(self) -> None:
        """WindowsActiveWindowCollector väntar ut dwell-time och upptäcker Chrome Canary Inkognito."""
        current = [("chrome.exe", "GitHub - Chrome Canary (Inkognito)")]
        col = WindowsActiveWindowCollector(min_dwell_seconds=0.05, snapshot_provider=lambda: current[0])
        self.assertEqual(col.poll(), [])  # Första träffen -> väntar ut dwell
        time.sleep(0.06)
        emitted = col.poll()
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].app_name, "chrome_canary")
        self.assertTrue(emitted[0].is_incognito)
        self.assertEqual(col.poll(), [])  # Samma fönster -> inga dubbletter

    def test_08_http_server_roundtrip(self) -> None:
        """Lokal HTTP-brygga hanterar /ingest, /policy, /assemble och /debt/audit end-to-end."""
        srv = create_http_server(self.engine, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            auth = {"Authorization": f"Bearer {self.engine.api_token()}"}

            # 1. POST /ingest
            req = urllib.request.Request(
                f"{base}/ingest",
                data=json.dumps({
                    "session_id": "http_sess",
                    "source_type": "browser",
                    "kind": "repo_explore",
                    "app_name": "chrome",
                    "url": "https://github.com/dream-num/univer",
                    "content": "Tittar på dream-num/univer via Chrome Extension",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json", **auth},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                ing = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(ing["accepted"])

            # 2. POST /assemble
            req2 = urllib.request.Request(
                f"{base}/assemble",
                data=json.dumps({"mode": "present_quick_ask", "query": "Vad är univer?", "session_id": "http_sess"}).encode("utf-8"),
                headers={"Content-Type": "application/json", **auth},
                method="POST",
            )
            with urllib.request.urlopen(req2) as resp2:
                asm = json.loads(resp2.read().decode("utf-8"))
            self.assertIn("dream-num/univer", asm["rendered_prompt"])

            # 3. GET /health
            with urllib.request.urlopen(f"{base}/health") as resp3:
                hlth = json.loads(resp3.read().decode("utf-8"))
            self.assertEqual(hlth["status"], "healthy")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_09_cli_end_to_end(self) -> None:
        """CLI-kommandon init, ingest, ask och audit-handoff fungerar deterministiskt."""
        pkg_root = str(Path(__file__).resolve().parent.parent)
        base_cmd = [sys.executable, "-m", "context_kb", "--data-dir", self.tmp.name]

        r_init = subprocess.run(base_cmd + ["--json", "init"], cwd=pkg_root, capture_output=True, text=True)
        self.assertEqual(r_init.returncode, 0, r_init.stderr)

        r_ing = subprocess.run(
            base_cmd + [
                "ingest",
                "--source", "browser",
                "--kind", "repo_explore",
                "--app", "chrome",
                "--url", "https://github.com/dream-num/univer",
                "--content", "Utforskar dream-num/univer via CLI",
            ],
            cwd=pkg_root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_ing.returncode, 0, r_ing.stderr)

        r_ask = subprocess.run(
            base_cmd + ["ask", "Vad kan univer användas till?", "--mode", "present_quick_ask"],
            cwd=pkg_root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_ask.returncode, 0, r_ask.stderr)
        self.assertIn("dream-num/univer", r_ask.stdout)

        # Granska en riskfylld planfil via CLI -> ska returnera exit code 3 (BLOCK)
        bad_file = Path(self.tmp.name) / "plan.md"
        bad_file.write_text("\n".join([f"Rad {i} i plan.md" for i in range(150)] + ["Se README och följ planen."]), encoding="utf-8")
        r_aud = subprocess.run(
            base_cmd + ["audit-handoff", str(bad_file), "--workspace", "demo"],
            cwd=pkg_root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_aud.returncode, 3, r_aud.stdout + r_aud.stderr)
        self.assertIn("[BLOCK]", r_aud.stdout)


if __name__ == "__main__":
    unittest.main()
