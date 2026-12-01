# -*- coding: utf-8 -*-
"""
Fångst (fas 2b i docs/FORSLAG.md): fönster, vistelsetid, terminal och dokument.

Syftestester: varje källa ger sin händelsetyp, samma aktivitet rapporteras en gång, och det som
inte säger något lagras aldrig.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from context_kb import ContextEngine, ContextSourceType, EventKind, RawContextEvent, create_http_server
from context_kb.collectors import DocumentCollector, WindowsActiveWindowCollector
from context_kb.models import ClaimKind, NodeType

REPO_ROOT = Path(__file__).resolve().parent.parent
CANARY_EXE = r"C:\Users\x\AppData\Local\Google\Chrome SxS\Application\chrome.exe"
CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


class SourceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.engine = ContextEngine(db_path=str(self.data / "ctx.sqlite3"), memory_dir=str(self.data / "memory"))

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def restart(self) -> None:
        self.engine.close()
        self.engine = ContextEngine(db_path=str(self.data / "ctx.sqlite3"), memory_dir=str(self.data / "memory"))

    def visit(self, url: str, title: str = "Sida", **extra):
        return self.engine.ingest_sync(
            RawContextEvent(
                source_type=ContextSourceType.BROWSER, kind=EventKind.URL_VISIT, app_name="chrome",
                window_title=title, url=url, content=f"{title} ({url})", **extra,
            )
        )

    def kinds(self) -> list:
        return [e.kind for e in self.engine.store.get_all_events()]


class TestWindowCollector(SourceTestCase):
    def poll_twice(self, snapshot, **kwargs):
        collector = WindowsActiveWindowCollector(min_dwell_seconds=0, snapshot_provider=lambda: snapshot, **kwargs)
        collector.poll()  # första avläsningen väntar ut flimmer
        return collector.poll()

    def test_canary_is_recognized_by_program_path(self) -> None:
        events = self.poll_twice(("chrome.exe", "Nyheter - Google Chrome", CANARY_EXE))
        self.assertEqual([e.app_name for e in events], ["chrome_canary"])
        self.assertEqual([e.app_name for e in self.poll_twice(("chrome.exe", "Nyheter - Google Chrome", CHROME_EXE))], ["chrome"])
        # Äldre form utan sökväg fungerar som förut.
        self.assertEqual([e.app_name for e in self.poll_twice(("code.exe", "main.py"))], ["vscode"])

    def test_browser_is_reported_once_when_the_extension_is_alive(self) -> None:
        snapshot = ("chrome.exe", "Nyheter - Google Chrome", CHROME_EXE)
        self.assertFalse(self.engine.extension_recent())
        self.assertEqual(len(self.poll_twice(snapshot, browser_reported=self.engine.extension_recent)), 1)

        self.visit("https://example.com/nyheter", "Nyheter")
        self.assertTrue(self.engine.extension_recent())
        self.assertEqual(self.poll_twice(snapshot, browser_reported=self.engine.extension_recent), [])
        # Andra program berörs inte.
        self.assertEqual(len(self.poll_twice(("code.exe", "main.py", ""), browser_reported=self.engine.extension_recent)), 1)

        # Kommer du tillbaka till webbläsaren långt senare har tillägget inget sagt, och fönstret rapporteras.
        self.engine._last_extension_event -= 60
        self.assertEqual(len(self.poll_twice(snapshot, browser_reported=self.engine.extension_recent)), 1)

    def test_page_stopped_by_policy_is_not_filled_in_by_the_window(self) -> None:
        res = self.visit("https://example.com/privat", "Privat", is_incognito=True)
        self.assertFalse(res.accepted)
        self.assertTrue(self.engine.extension_recent())


class TestDwell(SourceTestCase):
    def test_reading_a_page_gives_it_a_card_and_passing_does_not(self) -> None:
        self.visit("https://example.com/artikel?utm=x", "Lång artikel")
        self.visit("https://example.com/annan", "Förbi")

        first = self.engine.record_dwell("https://example.com/artikel?utm=x", 60)
        self.assertEqual((first["matched"], first["dwell_seconds"], first["read_event_id"]), (True, 60.0, None))
        self.assertIsNone(self.engine.store.get_node_by_key("url:example.com/artikel"))

        second = self.engine.record_dwell("https://example.com/artikel?utm=x", 150)
        self.assertEqual(second["dwell_seconds"], 210.0)
        self.assertIsNotNone(second["read_event_id"])
        card = self.engine.store.get_node_by_key("url:example.com/artikel")
        self.assertEqual((card.node_type, card.title), (NodeType.URL_RESOURCE, "Lång artikel"))
        self.assertEqual(card.claims[0].text, "Läste Lång artikel i 3 min")
        self.assertEqual(card.related_urls, ["https://example.com/artikel?utm=x"])

        self.engine.record_dwell("https://example.com/annan", 20)
        self.assertIsNone(self.engine.store.get_node_by_key("url:example.com/annan"))
        # Mer tid på en redan läst sida ger ingen ny händelse.
        self.assertIsNone(self.engine.record_dwell("https://example.com/artikel?utm=x", 400)["read_event_id"])

    def test_dwell_for_unknown_or_stopped_pages_is_dropped(self) -> None:
        self.assertEqual(self.engine.record_dwell("https://example.com/aldrig-besökt", 600), {"matched": False})
        self.visit("https://example.com/privat", "Privat", is_incognito=True)
        self.assertEqual(self.engine.record_dwell("https://example.com/privat", 600), {"matched": False})
        self.assertEqual(self.engine.store.get_stats()["events"], 0)

    def test_reading_a_repository_page_strengthens_the_repository_card(self) -> None:
        self.visit("https://github.com/dream-num/univer", "dream-num/univer")
        self.engine.record_dwell("https://github.com/dream-num/univer", 99999)  # räknas högst 30 min
        repo = self.engine.store.get_node_by_key("repo:dream-num/univer")
        self.assertEqual([c.text for c in repo.claims if c.kind == ClaimKind.SEEN][-1], "Läste dream-num/univer i 30 min")
        self.assertEqual([n.node_type for n in self.engine.store.get_all_nodes()], [NodeType.REPOSITORY])


class TestShell(SourceTestCase):
    def test_clone_failure_and_test_run_become_events_and_the_rest_does_not(self) -> None:
        work = Path(self.tmp.name) / "arbete" / "mitt-projekt"
        (work / ".git").mkdir(parents=True)
        (work / "src").mkdir()

        self.engine.shell_command("git clone git@github.com:dream-num/univer.git", cwd=str(work.parent))
        self.engine.shell_command("git clone --depth 1 https://gitlab.com/acme/verktyg.git", cwd=str(work.parent))
        self.engine.shell_command("python -m pytest -q", cwd=str(work / "src"), exit_code=0)
        self.engine.shell_command("npm run build", cwd=str(work / "src"), exit_code=2)
        self.assertEqual(self.engine.shell_command("ls -la", cwd=str(work)), [])
        self.assertEqual(self.engine.shell_command("git clone https://github.com/acme/misslyckad", cwd=str(work), exit_code=128)[0].accepted, True)

        self.assertEqual(
            self.kinds(),
            [EventKind.REPO_CLONE, EventKind.REPO_CLONE, EventKind.CODE_CONTEXT, EventKind.ERROR_SEEN, EventKind.ERROR_SEEN],
        )
        store = self.engine.store
        github = store.get_node_by_key("repo:dream-num/univer")
        self.assertEqual((github.claims[0].kind, github.decision_mentions), (ClaimKind.STATUS, 1))
        gitlab = store.get_node_by_key("repo:gitlab.com/acme/verktyg")
        self.assertEqual(gitlab.related_urls, ["https://gitlab.com/acme/verktyg"])
        # Felet och testkörningen hamnar på projektet de kördes i (närmaste git-mapp uppåt).
        project = store.get_node_by_key("project:mitt-projekt")
        self.assertEqual([c.kind for c in project.claims][:2], [ClaimKind.STATE, ClaimKind.SYMPTOM])
        pitfalls = [n for n in store.get_all_nodes() if n.node_type == NodeType.PITFALL]
        self.assertEqual(len(pitfalls), 2)
        self.assertIn("npm run build", pitfalls[0].claims[0].text + pitfalls[1].claims[0].text)
        # En misslyckad klon är ett fel om det repot, aldrig en klon av det.
        failed = store.get_node_by_key("repo:acme/misslyckad")
        self.assertEqual(([c.kind for c in failed.claims], failed.decision_mentions), ([ClaimKind.SYMPTOM], 0))

    def test_secret_in_a_failed_command_is_masked(self) -> None:
        self.engine.shell_command('curl -H "Authorization: Bearer abcdefghijklmnop123456" https://api.example.com', exit_code=22)
        self.assertNotIn("abcdefghijklmnop123456", self.engine.store.get_all_events()[0].content)

    def test_tool_gets_a_card_after_repeated_use(self) -> None:
        for _ in range(4):
            self.assertEqual(self.engine.shell_command("uv sync"), [])
        self.assertIsNone(self.engine.store.get_node_by_key("tool:uv"))
        self.restart()  # räkningen överlever en omstart
        results = self.engine.shell_command("uv.exe run app.py")
        self.assertEqual(len(results), 1)
        self.assertEqual(self.engine.store.get_node_by_key("tool:uv").node_type, NodeType.TOOL)
        for _ in range(10):
            self.engine.shell_command("cd ..")
            self.engine.shell_command("uv sync")
        self.assertIsNone(self.engine.store.get_node_by_key("tool:cd"))
        self.assertEqual(self.engine.store.get_stats()["events"], 1)  # kortet skapas en gång


class TestHttpAndRealPowerShell(SourceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.srv = create_http_server(self.engine, host="127.0.0.1", port=0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.engine.api_token()}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())

    def test_shell_and_dwell_endpoints(self) -> None:
        out = self.post("/shell", {"command": "git clone https://github.com/acme/via-http", "cwd": self.tmp.name, "exit_code": 0})
        self.assertEqual(len(out["events"]), 1)
        self.assertIsNotNone(self.engine.store.get_node_by_key("repo:acme/via-http"))
        self.visit("https://example.com/sida")
        self.assertEqual(self.post("/dwell", {"url": "https://example.com/sida", "seconds": 30})["dwell_seconds"], 30.0)

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "kräver Windows PowerShell")
    def test_the_hook_reaches_the_service_from_a_real_powershell(self) -> None:
        script = Path(self.tmp.name) / "kor_kroken.ps1"
        script.write_text(
            f'. "{REPO_ROOT / "hooks" / "contextkb.ps1"}"\n'
            'Send-ContextKBCommand -CommandLine "git clone https://github.com/acme/from-powershell" -ExitCode 0 -Cwd $env:TEMP -Wait\n'
            'Send-ContextKBCommand -CommandLine "npm run build" -ExitCode 3 -Cwd $env:TEMP -Wait\n',
            encoding="utf-8",
        )
        env = dict(os.environ, CTXKB_URL=self.base, CTXKB_TOKEN_FILE=str(self.data / "api_token"))
        self.engine.api_token()  # skriver tokenfilen bredvid databasen
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        deadline = time.time() + 5
        while time.time() < deadline and len(self.engine.store.get_all_events()) < 2:
            time.sleep(0.1)
        self.assertEqual(self.kinds(), [EventKind.REPO_CLONE, EventKind.ERROR_SEEN])
        self.assertIsNotNone(self.engine.store.get_node_by_key("repo:acme/from-powershell"))


class TestDocumentWatcher(SourceTestCase):
    BAD_PLAN = "\n".join([f"Steg {i}: uppdatera modulen enligt arkitektur.md" for i in range(1, 140)] + ["se README som vanligt"])

    def collector(self) -> DocumentCollector:
        return DocumentCollector(
            [Path(self.tmp.name) / "projekt"],
            memory=self.engine.collector_memory("document_watcher"),
            min_interval_seconds=0,
        )

    def test_new_plan_gets_a_verdict_and_old_documents_do_not_flood(self) -> None:
        project = Path(self.tmp.name) / "projekt" / "app"
        (project / ".git").mkdir(parents=True)
        (project / "node_modules" / "paket").mkdir(parents=True)
        old = project / "gammal-plan.md"
        old.write_text("En gammal plan", encoding="utf-8")
        os.utime(old, (time.time() - 86400 * 30,) * 2)
        (project / "node_modules" / "paket" / "plan.md").write_text("ska inte läsas", encoding="utf-8")
        (project / "anteckningar.md").write_text("matchar inget mönster", encoding="utf-8")

        self.assertEqual(self.engine.poll_collector(self.collector()), [])  # gamla filer noteras tyst
        self.assertEqual(self.engine.store.get_stats()["events"], 0)

        plan = project / "PLAN-ny-funktion.md"
        plan.write_text(self.BAD_PLAN, encoding="utf-8")
        results = self.engine.poll_collector(self.collector())
        self.assertEqual(len(results), 1)
        event = self.engine.store.get_all_events()[0]
        self.assertEqual((event.kind, event.source_type, event.workspace), (EventKind.AGENT_HANDOFF, ContextSourceType.DOCUMENT, "app"))
        debts = self.engine.store.get_open_comm_debt()
        self.assertEqual(len(debts), 1)
        self.assertEqual((debts[0].verdict, debts[0].source_event_id), ("BLOCK", event.event_id))
        self.assertEqual(debts[0].artifact_estimated_lines, 140)
        self.assertTrue(debts[0].implicit_assumptions)  # hittade "se README" och "som vanligt" i filen

        # Omstart utan ändring ger ingenting. En ändrad fil granskas om, och den nya domen ersätter den gamla.
        self.restart()
        self.assertEqual(self.engine.poll_collector(self.collector()), [])
        plan.write_text(self.BAD_PLAN + "\n\nÄnnu ett steg.", encoding="utf-8")
        self.assertEqual(len(self.engine.poll_collector(self.collector())), 1)
        debts = self.engine.store.get_open_comm_debt()
        self.assertEqual(len(debts), 1)
        self.assertEqual(debts[0].artifact_estimated_lines, 142)

    def test_scan_is_throttled(self) -> None:
        project = Path(self.tmp.name) / "projekt"
        project.mkdir(parents=True)
        collector = DocumentCollector([project], min_interval_seconds=60)
        (project / "plan.md").write_text(self.BAD_PLAN, encoding="utf-8")
        self.assertEqual(len(collector.poll()), 1)
        (project / "plan2.md").write_text(self.BAD_PLAN, encoding="utf-8")
        self.assertEqual(collector.poll(), [])  # inom intervallet läses mappen inte om


if __name__ == "__main__":
    unittest.main()
