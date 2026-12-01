# -*- coding: utf-8 -*-
"""
Skrivaren (fas 1e i docs/FORSLAG.md): en transaktion per händelse, idempotens, policy som följer
med mellan processer och ett intag vars kostnad inte växer med kunskapsbasen.

Syftestest: ett avbrott lämnar inga halva händelser.
"""

from __future__ import annotations

import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from context_kb import ContextEngine, ContextSourceType, EventKind, RawContextEvent
from context_kb.models import utc_now
from context_kb.store import SQLiteContextKnowledgeStore

REPO_ROOT = str(Path(__file__).resolve().parent.parent)

KILLED_MID_EVENT = """
import os, sys
sys.path.insert(0, {repo!r})
from context_kb import ContextEngine, ContextSourceType, EventKind, RawContextEvent
from context_kb.pipeline import CommunicationDebtDetectorStep

engine = ContextEngine(db_path={db!r}, memory_dir={mem!r})

def event(content, url):
    return RawContextEvent(session_id="s", source_type=ContextSourceType.BROWSER, kind=EventKind.REPO_EXPLORE,
                           app_name="chrome", url=url, content=content)

assert engine.ingest_sync(event("forsta handelsen", "https://github.com/acme/forsta")).accepted

async def die(self, ctx):
    os._exit(3)  # processen dör i sista steget, mitt i händelsens transaktion

CommunicationDebtDetectorStep.execute = die
engine.ingest_sync(event("AVBRUTEN handelse", "https://github.com/acme/avbruten"))
"""


class WriterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ctx.sqlite3")
        self.mem = str(Path(self.tmp.name) / "memory")
        self.engine = ContextEngine(db_path=self.db, memory_dir=self.mem)
        self.t0 = utc_now() - timedelta(hours=2)
        self.seq = 0

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def event(self, **overrides) -> RawContextEvent:
        self.seq += 1
        base = dict(
            timestamp=self.t0 + timedelta(seconds=10 * self.seq),
            session_id="s",
            source_type=ContextSourceType.BROWSER,
            kind=EventKind.REPO_EXPLORE,
            app_name="chrome",
            url="https://github.com/dream-num/univer",
            content="Tittar på univer",
            workspace="proj",
        )
        base.update(overrides)
        return RawContextEvent(**base)

    def shard_lines(self) -> int:
        return sum(len(p.read_text(encoding="utf-8").splitlines()) for p in (Path(self.mem) / "shards").glob("*.jsonl"))


class TestAtomicEvents(WriterTestCase):
    def test_known_event_id_is_ignored(self) -> None:
        first = self.event()
        self.assertTrue(self.engine.ingest_sync(first).accepted)
        again = self.event(event_id=first.event_id, content="samma id, annat innehåll")
        res = self.engine.ingest_sync(again)
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejection_reason, "duplicate_event_id")
        self.assertEqual(self.engine.store.get_stats()["events"], 1)
        self.assertEqual(self.engine.store.get_node_by_key("repo:dream-num/univer").occurrence_count, 1)
        self.assertEqual(self.shard_lines(), 1)

    def test_failing_step_leaves_no_partial_writes(self) -> None:
        """Kastar ett steg mitt i sina skrivningar rullas just det steget tillbaka; resten av händelsen står kvar."""
        original = SQLiteContextKnowledgeStore.upsert_edge
        calls = {"n": 0}

        def flaky(store, edge):
            calls["n"] += 1
            if calls["n"] > 2:
                raise RuntimeError("trasigt steg")
            return original(store, edge)

        with mock.patch.object(SQLiteContextKnowledgeStore, "upsert_edge", flaky):
            res = self.engine.ingest_sync(self.event(tags=["alfa", "beta"]))  # fyra kort ger sex kanter
        self.assertTrue(res.accepted)
        self.assertTrue(any("KnowledgeDistillationStep" in e for e in res.errors))
        self.assertGreater(calls["n"], 2)
        stats = self.engine.store.get_stats()
        self.assertEqual((stats["events"], stats["episodes"]), (1, 1))
        self.assertEqual((stats["knowledge_nodes"], stats["knowledge_edges"], stats["claims"]), (0, 0, 0))
        self.assertEqual(self.engine.store._conn.execute("SELECT COUNT(*) FROM edge_sources").fetchone()[0], 0)

    def test_rejected_event_writes_no_file(self) -> None:
        with mock.patch.object(SQLiteContextKnowledgeStore, "save_event", side_effect=RuntimeError("disk")):
            self.assertFalse(self.engine.ingest_sync(self.event()).accepted)
        self.assertEqual(self.shard_lines(), 0)
        self.assertFalse((Path(self.mem) / "present_context.md").exists())

    def test_killed_process_leaves_no_half_event(self) -> None:
        self.engine.close()
        script = Path(self.tmp.name) / "killed.py"
        script.write_text(KILLED_MID_EVENT.format(repo=REPO_ROOT, db=self.db, mem=self.mem), encoding="utf-8")
        proc = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 3, proc.stderr)

        self.engine = ContextEngine(db_path=self.db, memory_dir=self.mem)
        store = self.engine.store
        self.assertEqual([e.content for e in store.get_all_events()], ["forsta handelsen"])
        self.assertEqual(len(store.get_latest_episode("s").steps), 1)
        self.assertIsNotNone(store.get_node_by_key("repo:acme/forsta"))
        self.assertIsNone(store.get_node_by_key("repo:acme/avbruten"))
        for table in ("episode_steps", "step_events", "claims", "claim_sources"):
            self.assertEqual(store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1, table)
        self.assertEqual(self.shard_lines(), 1)
        # Lagret är helt och tar emot nästa händelse som vanligt.
        self.assertTrue(self.engine.ingest_sync(self.event()).accepted)


class TestSharedState(WriterTestCase):
    def test_policy_changed_by_another_process_takes_effect(self) -> None:
        """CLI:t bredvid en igångvarande tjänst: stänger du av en källa där slutar tjänsten fånga den."""
        self.assertTrue(self.engine.ingest_sync(self.event()).accepted)
        other = ContextEngine(db_path=self.db, memory_dir=self.mem)
        try:
            other.toggle_source(ContextSourceType.BROWSER, False)
        finally:
            other.close()
        res = self.engine.ingest_sync(self.event())
        self.assertFalse(res.accepted)
        self.assertEqual(res.rejection_reason, "source_disabled:browser")

    def test_centrality_comes_from_maintenance(self) -> None:
        self.engine.ingest_sync(self.event(content="Går in på https://github.com/meta/astryx och https://github.com/dream-num/univer"))
        node = self.engine.store.get_node_by_key("repo:dream-num/univer")
        self.assertEqual(node.usefulness.graph_centrality, 0.0)  # nytt kort: okänd tills underhållet körts
        self.engine.maintain()
        node = self.engine.store.get_node_by_key("repo:dream-num/univer")
        self.assertGreater(node.usefulness.graph_centrality, 0.0)
        # Nästa händelse använder det senast kända värdet.
        self.engine.ingest_sync(self.event())
        self.assertGreater(self.engine.store.get_node_by_key("repo:dream-num/univer").usefulness.graph_centrality, 0.0)


class TestIntakeCost(WriterTestCase):
    def test_cost_per_event_does_not_grow_with_the_knowledge_base(self) -> None:
        times = []
        for i in range(600):
            evt = self.event(
                timestamp=self.t0 + timedelta(seconds=20 * i),
                url=f"https://github.com/org{i % 40}/repo{i}",
                workspace=f"w{i % 5}",
                tags=[f"t{i % 30}", f"u{i % 17}"],
                content=f"Tittar på repo {i}",
            )
            start = time.perf_counter()
            res = self.engine.ingest_sync(evt)
            times.append((time.perf_counter() - start) * 1000)
            self.assertTrue(res.accepted and not res.errors, res.errors)
        first, last = statistics.median(times[:100]), statistics.median(times[-100:])
        # Jämförelsen görs inom samma körning, så att testet mäter tillväxten och inte hur upptagen datorn är.
        # Absoluta tider mäts med tools/bench_ingest.py.
        self.assertLess(last, 3 * first + 5, f"första 100: {first:.1f} ms, sista 100: {last:.1f} ms")


if __name__ == "__main__":
    unittest.main()
