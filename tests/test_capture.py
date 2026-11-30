# -*- coding: utf-8 -*-
"""
Fångst (fas 2 i docs/FORSLAG.md), del a: sessioner, egna anteckningar och git-insamlaren.

Syftestester: insamlarnas fasta sessionsnamn påverkar ingenting, varje anteckningsslag blir rätt
kort med rätt status, och en omstart av git-insamlaren ändrar ingen poäng.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from context_kb import ContextEngine, ContextSourceType, EventKind, RawContextEvent
from context_kb.cli import main as cli_main
from context_kb.collectors import GitWorkspaceCollector, normalize_git_url
from context_kb.models import GENERATED_SESSION_RE, ClaimKind, VerificationStatus, utc_now


class CaptureTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "data" / "ctx.sqlite3")
        self.mem = str(Path(self.tmp.name) / "data" / "memory")
        self.engine = ContextEngine(db_path=self.db, memory_dir=self.mem)
        self.t0 = utc_now() - timedelta(hours=3)

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def restart(self) -> None:
        self.engine.close()
        self.engine = ContextEngine(db_path=self.db, memory_dir=self.mem)

    def event(self, minutes: float, **overrides) -> RawContextEvent:
        base = dict(
            timestamp=self.t0 + timedelta(minutes=minutes),
            source_type=ContextSourceType.BROWSER,
            kind=EventKind.URL_VISIT,
            app_name="chrome",
            url="https://example.com/sida",
            content=f"sida vid minut {minutes}",
        )
        base.update(overrides)
        return RawContextEvent(**base)

    def session_of(self, result) -> str:
        row = self.engine.store._conn.execute("SELECT session_id FROM events WHERE event_id = ?", (result.event_id,)).fetchone()
        return row["session_id"]


class TestSessions(CaptureTestCase):
    def test_one_session_per_work_pass_across_collectors(self) -> None:
        """Tillägg och fönsterinsamlare delar session; 30 minuters tystnad börjar en ny."""
        first = self.session_of(self.engine.ingest_sync(self.event(0, session_id="browser_live")))
        second = self.session_of(
            self.engine.ingest_sync(self.event(5, session_id="desktop_session", source_type=ContextSourceType.SYSTEM, kind=EventKind.APP_SWITCH, app_name="vscode", url=None))
        )
        third = self.session_of(self.engine.ingest_sync(self.event(25)))  # modellens standardnamn
        self.assertTrue(GENERATED_SESSION_RE.match(first))
        self.assertEqual({first, second, third}, {first})
        self.assertEqual(self.engine.store._conn.execute("SELECT COUNT(DISTINCT session_id) FROM events").fetchone()[0], 1)

        later = self.session_of(self.engine.ingest_sync(self.event(25 + 31)))
        self.assertNotEqual(later, first)
        self.assertTrue(GENERATED_SESSION_RE.match(later))

    def test_session_continues_after_restart_and_explicit_names_are_kept(self) -> None:
        first = self.session_of(self.engine.ingest_sync(self.event(0)))
        self.restart()
        self.assertEqual(self.session_of(self.engine.ingest_sync(self.event(10))), first)
        self.assertEqual(self.session_of(self.engine.ingest_sync(self.event(11, session_id="mitt-eget-pass"))), "mitt-eget-pass")

    def test_generated_session_ids_are_not_captured_text(self) -> None:
        """En fritextrensning på "ses" får aldrig träffa motorns egna sessions-id:n."""
        self.engine.ingest_sync(self.event(0, workspace="proj"))
        self.engine.ingest_sync(self.event(1, workspace="proj", session_id="hemlig-session-xyz"))
        report = self.engine.purge_text("ses_")
        self.assertEqual(report["events"], 0)
        self.assertEqual(self.engine.store.get_stats()["events"], 2)
        # Ett namn du själv valt är däremot fångad text.
        self.assertEqual(self.engine.purge_text("hemlig-session")["events"], 1)
        # Kortet som båda händelserna rörde står kvar, utan spår av den rensade sessionen.
        project = self.engine.store.get_node_by_key("project:proj")
        self.assertEqual(self.engine.store.get_stats()["events"], 1)
        self.assertTrue(all(GENERATED_SESSION_RE.match(s) for s in project.sessions_seen))


class TestNotes(CaptureTestCase):
    def test_each_kind_becomes_the_right_card(self) -> None:
        self.assertTrue(self.engine.note("decision", "Vi använder SQLite som lager", workspace="proj").accepted)
        self.assertTrue(self.engine.note("goal", "Sökning svarar under 100 ms", workspace="proj").accepted)
        self.assertTrue(self.engine.note("pitfall", "FTS5 saknas i äldre SQLite", workspace="proj").accepted)
        self.assertTrue(self.engine.note("note", "Kom ihåg att fråga om licensen").accepted)

        nodes = {n.node_type.value: n for n in self.engine.store.get_all_nodes()}
        self.assertEqual(set(nodes), {"decision", "domain_goal", "pitfall", "project"})
        self.assertEqual(nodes["decision"].claims[0].kind, ClaimKind.DECISION)
        self.assertEqual(nodes["domain_goal"].claims[0].kind, ClaimKind.OUTCOME)
        self.assertEqual(nodes["pitfall"].claims[0].kind, ClaimKind.SYMPTOM)
        self.assertEqual(nodes["decision"].claims[0].status, VerificationStatus.OBSERVED)

        relations = sorted(
            r[0] for r in self.engine.store._conn.execute("SELECT relation FROM knowledge_edges WHERE relation != 'CO_OCCURRED_IN_EVENT' AND relation != 'FOLLOWED_BY'")
        )
        self.assertEqual(relations, ["DECIDED_IN", "GOAL_OF", "SEEN_IN"])
        # Den fria anteckningen utan projekt finns som steg i episoden, där förgyllningen hämtar den.
        session = self.session_of(self.engine.note("note", "En anteckning till"))
        self.assertIn("En anteckning till", [s.detail for s in self.engine.store.get_latest_episode(session).steps])

    def test_agent_note_is_a_claim(self) -> None:
        self.engine.note("decision", "Agenten valde Redis", workspace="proj", actor="agent:planner")
        decision = next(n for n in self.engine.store.get_all_nodes() if n.node_type.value == "decision")
        self.assertEqual(decision.claims[0].status, VerificationStatus.AGENT_CLAIMED)
        self.assertEqual(decision.verification_status, VerificationStatus.AGENT_CLAIMED)

    def test_invalid_notes_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.engine.note("beslut", "fel slag")
        with self.assertRaises(ValueError):
            self.engine.note("decision", "   ")
        self.assertEqual(self.engine.store.get_stats()["events"], 0)

    def test_cli_note(self) -> None:
        self.engine.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main(["--db-path", self.db, "--memory-dir", self.mem, "note", "decision", "Beslut via CLI", "--workspace", "proj", "--tag", "arkitektur"])
        self.assertEqual(code, 0)
        self.assertIn('"accepted": true', out.getvalue())
        self.engine = ContextEngine(db_path=self.db, memory_dir=self.mem)
        self.assertIsNotNone(self.engine.store.get_node_by_key("concept:arkitektur"))


class TestGitCollector(CaptureTestCase):
    def make_repo(self, name: str, commit: str = "a" * 40, branch: str = "main", origin: str = "git@github.com:acme/{name}.git") -> Path:
        repo = Path(self.tmp.name) / "repos" / name
        git = repo / ".git"
        (git / "refs" / "heads").mkdir(parents=True)
        (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
        (git / "refs" / "heads" / branch).write_text(commit + "\n", encoding="utf-8")
        (git / "config").write_text(f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {origin.format(name=name)}\n\tfetch = +refs/heads/*\n', encoding="utf-8")
        return repo

    def collector(self, fresh_clone_seconds: float) -> GitWorkspaceCollector:
        return GitWorkspaceCollector(
            Path(self.tmp.name) / "repos",
            memory=self.engine.collector_memory("git_workspace"),
            fresh_clone_seconds=fresh_clone_seconds,
        )

    def test_url_forms_are_normalized(self) -> None:
        self.assertEqual(normalize_git_url("git@github.com:acme/alpha.git"), "https://github.com/acme/alpha")
        self.assertEqual(normalize_git_url("https://user:hemlig@gitlab.com/acme/alpha.git"), "https://gitlab.com/acme/alpha")
        self.assertEqual(normalize_git_url("ssh://git@codeberg.org/acme/alpha"), "https://codeberg.org/acme/alpha")

    def test_new_clone_is_an_action_and_existing_repo_is_not(self) -> None:
        self.make_repo("alpha")
        results = self.engine.poll_collector(self.collector(fresh_clone_seconds=10**9))  # nyskapad .git: en klon
        self.assertEqual([r.accepted for r in results], [True])
        repo = self.engine.store.get_node_by_key("repo:acme/alpha")
        self.assertEqual(repo.claims[0].kind, ClaimKind.STATUS)
        self.assertEqual(repo.decision_mentions, 1)
        self.assertEqual(
            self.engine.store._conn.execute("SELECT COUNT(*) FROM knowledge_edges WHERE relation = 'CLONED_INTO'").fetchone()[0], 1
        )

        self.make_repo("beta")
        self.engine.poll_collector(self.collector(fresh_clone_seconds=0))  # fanns redan: ingen handling
        beta = self.engine.store.get_node_by_key("repo:acme/beta")
        self.assertEqual(beta.claims[0].kind, ClaimKind.STATE)
        self.assertEqual(beta.decision_mentions, 0)

    def test_restart_changes_no_score(self) -> None:
        self.make_repo("alpha")
        self.make_repo("beta")
        first = self.engine.poll_collector(self.collector(0))
        self.assertEqual(len(first), 2)
        before = {n.canonical_key: (n.occurrence_count, n.decision_mentions, n.usefulness.composite_score) for n in self.engine.store.get_all_nodes()}
        for _ in range(4):
            self.restart()
            self.assertEqual(self.engine.poll_collector(self.collector(0)), [])
        after = {n.canonical_key: (n.occurrence_count, n.decision_mentions, n.usefulness.composite_score) for n in self.engine.store.get_all_nodes()}
        self.assertEqual(after, before)
        self.assertEqual(self.engine.store.get_stats()["events"], 2)

    def test_commit_and_branch_change_are_reported_once_each(self) -> None:
        repo = self.make_repo("alpha")
        collector = self.collector(0)
        self.engine.poll_collector(collector)
        self.assertEqual(self.engine.poll_collector(collector), [])

        (repo / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n", encoding="utf-8")
        results = self.engine.poll_collector(collector)
        self.assertEqual(len(results), 1)
        (repo / ".git" / "refs" / "heads" / "dev").write_text("b" * 40 + "\n", encoding="utf-8")
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/dev\n", encoding="utf-8")
        self.engine.poll_collector(collector)
        self.assertEqual(self.engine.poll_collector(collector), [])

        contents = [e.content for e in self.engine.store.get_all_events()]
        self.assertEqual(len(contents), 3)
        self.assertIn("Lokalt repo alpha finns i arbetsytan", contents[0])
        self.assertIn("Ny commit i alpha på gren main", contents[1])
        self.assertEqual(contents[2], "Bytte till gren dev i alpha")

    def test_state_is_saved_only_after_the_events_are_received(self) -> None:
        self.make_repo("alpha")
        collector = self.collector(0)
        with mock.patch.object(ContextEngine, "ingest_sync", side_effect=RuntimeError("avbrott")):
            with self.assertRaises(RuntimeError):
                self.engine.poll_collector(collector)
        self.restart()
        self.assertEqual(len(self.engine.poll_collector(self.collector(0))), 1)  # kommer igen efter avbrottet

    def test_memory_holds_no_captured_text(self) -> None:
        self.make_repo("hemligt-kundprojekt")
        self.engine.poll_collector(self.collector(0))
        rows = self.engine.store._conn.execute("SELECT state_key, state_value FROM collector_state").fetchall()
        self.assertEqual(len(rows), 1)
        for row in rows:
            self.assertRegex(row["state_key"], r"^[0-9a-f]{40}$")
            self.assertRegex(row["state_value"], r"^[0-9a-f]{40}:[0-9a-f]{40}$")


class TestRepositoryAddresses(CaptureTestCase):
    def keys(self, content: str) -> list:
        res = self.engine.ingest_sync(
            RawContextEvent(source_type=ContextSourceType.TERMINAL, kind=EventKind.NOTE, app_name="powershell", content=content)
        )
        return res.touched_node_keys

    def test_every_form_of_a_github_address_gives_the_same_card(self) -> None:
        self.assertEqual(self.keys("git clone git@github.com:dream-num/univer.git"), ["repo:dream-num/univer"])
        self.assertEqual(self.keys("git clone https://github.com/dream-num/univer.git"), ["repo:dream-num/univer"])
        self.assertEqual(self.keys("ser https://github.com/dream-num/univer/issues/12"), ["repo:dream-num/univer"])
        self.assertEqual(self.engine.store.get_stats()["knowledge_nodes"], 1)

    def test_pages_that_are_not_repositories_give_no_card(self) -> None:
        self.assertEqual(self.keys("https://github.com/orgs/dream-num/repositories"), [])
        self.assertEqual(self.keys("https://github.com/marketplace/actions"), [])


if __name__ == "__main__":
    unittest.main()
