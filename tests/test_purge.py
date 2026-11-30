# -*- coding: utf-8 -*-
"""
Rensning i kaskad, säker radering och livslängd per lager (fas 1d i docs/FORSLAG.md).

Syftestest för M2: det du tar bort försvinner överallt. Kontrollen är en bytesökning utan
skiftläge i varje fil under datamappen (databas, WAL, FTS-index, minnesfiler, dagslogg).
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from typing import List
from unittest import mock

from context_kb import CaptureRule, ContextEngine, ContextSourceType, EventKind, RawContextEvent
from context_kb.models import ClaimKind, VerificationStatus, utc_now
from context_kb.store import SQLiteContextKnowledgeStore


def files_containing(root: str, needle: str) -> List[str]:
    """Namn på varje fil under ``root`` som innehåller ``needle``, oavsett skiftläge."""
    raw = needle.lower().encode("utf-8")
    hits: List[str] = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            if path.name.endswith("-shm"):
                continue
            raise
        if raw in data.lower():
            hits.append(path.name)
    return hits


class PurgeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = ContextEngine(
            db_path=str(Path(self.tmp.name) / "ctx.sqlite3"), memory_dir=str(Path(self.tmp.name) / "memory")
        )
        self.t0 = utc_now() - timedelta(minutes=5)
        self.seq = 0

    def tearDown(self) -> None:
        self.engine.close()
        self.tmp.cleanup()

    def ingest(self, **overrides):
        self.seq += 1
        base = dict(
            timestamp=self.t0 + timedelta(seconds=10 * self.seq),
            session_id="s",
            source_type=ContextSourceType.BROWSER,
            kind=EventKind.URL_VISIT,
            app_name="chrome",
            window_title="Vanlig sida",
            url="https://example.com/ok",
            content="vanlig sida om sqlite",
            workspace="proj",
        )
        base.update(overrides)
        res = self.engine.ingest_sync(RawContextEvent(**base))
        self.assertTrue(res.accepted, res.errors)
        self.assertEqual(res.errors, [])
        return res

    def ingest_secret(self, **overrides):
        base = dict(
            window_title="CANARYPURGE7 hemlig sida",
            url="https://secret-site.example/p?q=CANARYPURGE7",
            content="CANARYPURGE7 läser https://github.com/hemlig-org/canarypurge-repo",
            tags=["canarypurgetag"],
        )
        base.update(overrides)
        return self.ingest(**base)

    def add_secret_rule(self) -> None:
        self.engine.add_capture_rule(CaptureRule(rule_id="drop_secret", name="Hemlig sajt", url_pattern=r"secret-site\.example"))


class TestCascade(PurgeTestCase):
    def test_rule_purge_removes_every_trace_and_keeps_the_rest(self) -> None:
        self.ingest_secret()
        self.ingest()
        self.assertTrue(files_containing(self.tmp.name, "canarypurge"))
        self.assertIsNotNone(self.engine.store.get_node_by_key("repo:hemlig-org/canarypurge-repo"))

        self.add_secret_rule()
        self.assertEqual(self.engine.purge_matching_policy(), 1)

        self.assertEqual(files_containing(self.tmp.name, "canarypurge"), [])
        report = self.engine.last_purge_report
        self.assertEqual((report["events"], report["steps"], report["nodes"], report["shard_lines"]), (1, 1, 2, 1))

        # Det som vilade på andra händelser står kvar, omräknat.
        store = self.engine.store
        self.assertIsNone(store.get_node_by_key("repo:hemlig-org/canarypurge-repo"))
        self.assertIsNone(store.get_node_by_key("concept:canarypurgetag"))
        project = store.get_node_by_key("project:proj")
        self.assertEqual(project.summary, "vanlig sida om sqlite")
        self.assertEqual(project.related_urls, ["https://example.com/ok"])
        self.assertEqual(project.tags, [])
        self.assertEqual(project.occurrence_count, 1)
        episode = store.get_latest_episode("s")
        self.assertEqual([s.detail for s in episode.steps], ["vanlig sida om sqlite"])
        self.assertEqual((episode.title, episode.entities), ("proj", ["proj"]))
        stats = store.get_stats()
        self.assertEqual((stats["events"], stats["knowledge_nodes"], stats["knowledge_edges"]), (1, 1, 0))

    def test_episode_and_debt_follow_their_event(self) -> None:
        self.ingest_secret(
            kind=EventKind.AGENT_HANDOFF,
            actor="agent:planner",
            content="CANARYPURGE7: följ planen och se README som vanligt.",
            metadata={"target_actor": "agent:coder", "artifact_lines": 300},
        )
        self.assertEqual(len(self.engine.store.get_open_comm_debt()), 1)
        self.add_secret_rule()
        self.engine.purge_matching_policy()
        self.assertEqual(self.engine.store.get_open_comm_debt(), [])
        self.assertIsNone(self.engine.store.get_latest_episode("s"))
        self.assertEqual(files_containing(self.tmp.name, "canarypurge"), [])

    def test_purge_has_no_upper_limit(self) -> None:
        for i in range(5):
            self.ingest_secret(content=f"CANARYPURGE7 sida {i}")
        self.add_secret_rule()
        self.assertEqual(self.engine.purge_matching_policy(batch_size=2), 5)
        self.assertEqual(files_containing(self.tmp.name, "canarypurge"), [])

    def test_interrupted_purge_changes_nothing_and_can_be_rerun(self) -> None:
        self.ingest_secret()
        self.ingest()
        self.add_secret_rule()
        with mock.patch.object(SQLiteContextKnowledgeStore, "upsert_node", side_effect=RuntimeError("avbrott")):
            with self.assertRaises(RuntimeError):
                self.engine.purge_matching_policy()
        stats = self.engine.store.get_stats()
        self.assertEqual((stats["events"], stats["knowledge_nodes"]), (2, 3))
        self.assertEqual(len(self.engine.store.get_latest_episode("s").steps), 2)

        self.assertEqual(self.engine.purge_matching_policy(), 1)
        self.assertEqual(files_containing(self.tmp.name, "canarypurge"), [])


class TestTextPurgeAndCardDelete(PurgeTestCase):
    def test_text_purge_covers_events_and_older_material(self) -> None:
        self.ingest()
        self.ingest(content="en sida som nämner canarylegacy9 med små bokstäver", url="https://example.com/annan")
        # Äldre material utan källhändelse, som efter en migrering från v1.
        project = self.engine.store.get_node_by_key("project:proj")
        project.add_claim(ClaimKind.STATE, "CANARYLEGACY9 gammal text", VerificationStatus.OBSERVED, "legacy:node_x")
        self.engine.store.upsert_node(project)
        self.assertTrue(files_containing(self.tmp.name, "canarylegacy9"))

        report = self.engine.purge_text("CANARYLEGACY9")
        self.assertEqual(report["events"], 1)
        self.assertGreaterEqual(report["claims"], 2)
        self.assertEqual(files_containing(self.tmp.name, "canarylegacy9"), [])
        project = self.engine.store.get_node_by_key("project:proj")
        self.assertEqual(project.facts, [])
        self.assertEqual(project.summary, "vanlig sida om sqlite")

    def test_every_text_column_is_covered_or_exempt(self) -> None:
        """
        Varje textkolumn i schemat ska antingen sökas av fritextrensningen eller vara uttryckligen
        undantagen. En ny tabell eller kolumn fäller testet tills någon har tagit ställning.
        """
        store = self.engine.store
        tables = [
            r[0]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'fts_%' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        undecided = []
        for table in tables:
            decided = set(store.PURGE_TEXT_COLUMNS.get(table, ())) | set(store.PURGE_TEXT_EXEMPT.get(table, ()))
            for column in store._conn.execute(f"PRAGMA table_info({table})").fetchall():
                if column["type"].upper() == "TEXT" and column["name"] not in decided:
                    undecided.append(f"{table}.{column['name']}")
        self.assertEqual(undecided, [])

    def test_text_purge_searches_every_covered_column(self) -> None:
        """En kanarie i varje sökt kolumn, en rad i taget: efter rensning finns den inte i någon fil."""
        store = self.engine.store
        keys = {"events": "event_id", "episode_steps": "step_id", "episodes": "episode_id", "claims": "claim_id",
                "knowledge_nodes": "node_id", "communication_debt": "debt_id"}
        self.ingest_secret(
            kind=EventKind.AGENT_HANDOFF,
            actor="agent:planner",
            content="Följ planen och se README som vanligt.",
            window_title="Plan",
            url="https://example.com/plan",
            tags=["handoff"],
            metadata={"target_actor": "agent:coder", "artifact_lines": 300},
        )
        for table, columns in store.PURGE_TEXT_COLUMNS.items():
            for column in columns:
                canary = f"canarycol{abs(hash((table, column))) % 10**8}"
                self.ingest(content=f"utfyllnad {table} {column}", tags=["x"], metadata={"k": "v"})
                if table == "communication_debt":
                    self.engine.store.save_comm_debt(self.engine.auditor.audit_text("se README som vanligt", workspace="proj"))
                key = keys[table]
                row = store._conn.execute(f"SELECT {key} FROM {table} ORDER BY rowid DESC LIMIT 1").fetchone()
                self.assertIsNotNone(row, table)
                value = f'["{canary}"]' if column.endswith("_json") else canary
                if table == "knowledge_nodes" and column == "canonical_key":
                    value = f"concept:{canary}"
                store._conn.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", (value, row[0]))
                store._conn.commit()
                self.assertTrue(files_containing(self.tmp.name, canary), f"{table}.{column}")
                self.engine.purge_text(canary)
                self.assertEqual(files_containing(self.tmp.name, canary), [], f"{table}.{column}")

    def test_text_purge_reaches_debt_from_an_audited_file(self) -> None:
        """En skuld som skapats genom granskning av en fil har ingen källhändelse men ska ändå gå att rensa."""
        plan = Path(self.tmp.name) / "plan.md"
        plan.write_text(
            "\n".join([f"Steg {i}: uppdatera enligt private-project.py" for i in range(1, 140)] + ["se README som vanligt"]),
            encoding="utf-8",
        )
        record = self.engine.audit_handoff_file(str(plan), workspace="proj")
        self.assertNotEqual(record.verdict, "PASS")
        self.assertIsNone(record.source_event_id)
        self.assertTrue(files_containing(self.tmp.name + "/ctx.sqlite3", "private-project") or files_containing(self.tmp.name, "private-project"))

        report = self.engine.purge_text("private-project")
        self.assertEqual(report["debts"], 1)
        self.assertEqual(self.engine.store.get_open_comm_debt(), [])
        plan.unlink()  # granskad fil ligger utanför lagret; här kontrolleras bara ContextKB:s egna filer
        self.assertEqual(files_containing(self.tmp.name, "private-project"), [])

    def test_text_purge_finds_text_as_stored_inside_json(self) -> None:
        """En Windows-sökväg lagras med dubblerade bakstreck i JSON-kolumner och ska hittas ändå."""
        self.ingest(tags=[r"C:\hemligt\canarypath"])
        self.assertTrue(files_containing(self.tmp.name, "canarypath"))
        self.engine.purge_text(r"C:\hemligt\canarypath")
        self.assertEqual(files_containing(self.tmp.name, "canarypath"), [])

    def test_text_purge_requires_three_characters(self) -> None:
        self.ingest()
        with self.assertRaises(ValueError):
            self.engine.purge_text("ab")
        self.assertEqual(self.engine.store.get_stats()["events"], 1)

    def test_delete_card_removes_card_and_edges_but_not_history(self) -> None:
        self.ingest(content="Tittar på https://github.com/dream-num/univer")
        self.assertGreater(self.engine.store.get_stats()["knowledge_edges"], 0)
        report = self.engine.delete_card("repo:dream-num/univer")
        self.assertEqual(report["nodes"], 1)
        store = self.engine.store
        self.assertIsNone(store.get_node_by_key("repo:dream-num/univer"))
        stats = store.get_stats()
        self.assertEqual((stats["knowledge_edges"], stats["events"]), (0, 1))
        self.assertNotIn("repo:dream-num/univer", [n.canonical_key for n in store.search_nodes("univer")])
        self.assertEqual(self.engine.delete_card("repo:finns-inte/alls")["nodes"], 0)


class TestRetention(PurgeTestCase):
    def test_each_layer_has_its_lifetime(self) -> None:
        old = utc_now() - timedelta(days=40)
        noise = self.ingest(
            timestamp=old,
            session_id="brus",
            source_type=ContextSourceType.SYSTEM,
            kind=EventKind.APP_SWITCH,
            app_name="outlook",
            window_title="Inkorg - CANARYNOISE4",
            url=None,
            workspace=None,
            content="Aktivt fönster: Inkorg - CANARYNOISE4",
        )
        clone = self.ingest(
            timestamp=old + timedelta(hours=1),
            session_id="arbete",
            source_type=ContextSourceType.IDE,
            kind=EventKind.REPO_CLONE,
            app_name="devin_ide",
            url="https://github.com/dream-num/univer",
            workspace=None,
            content="Klonar https://github.com/dream-num/univer CANARYKEEP5",
        )
        recent = self.ingest(session_id="nu")
        old_shards = list((Path(self.tmp.name) / "memory" / "shards").glob(old.strftime("%Y-%m-%d") + "*"))
        self.assertTrue(old_shards)

        result = self.engine.maintain()
        retention = result["retention"]
        self.assertEqual((retention["noise_events"], retention["noise_episodes"]), (1, 1))
        self.assertGreaterEqual(retention["shard_files"], 1)

        # Brus: borta ur varje fil.
        self.assertEqual(files_containing(self.tmp.name, "canarynoise4"), [])
        events = {e.event_id: e for e in self.engine.store.get_all_events()}
        self.assertNotIn(noise.event_id, events)
        # Händelse som bär kunskap: innehållet töms, fälten som regler matchar på står kvar.
        self.assertEqual(events[clone.event_id].content, "")
        self.assertEqual(events[clone.event_id].url, "https://github.com/dream-num/univer")
        self.assertEqual(events[recent.event_id].content, "vanlig sida om sqlite")
        # Kunskapen och episoden (yngre än 90 dagar) finns kvar.
        node = self.engine.store.get_node_by_key("repo:dream-num/univer")
        self.assertEqual(node.facts, ["[status] Klonar https://github.com/dream-num/univer CANARYKEEP5"])
        self.assertIsNotNone(self.engine.store.get_latest_episode("arbete"))
        self.assertFalse(any(p.exists() for p in old_shards))

        # Efter 90 dagar försvinner episoden. Kortet står kvar med sitt påstående och sin källa.
        self.engine.maintain(reference_time=utc_now() + timedelta(days=60))
        self.assertIsNone(self.engine.store.get_latest_episode("arbete"))
        node = self.engine.store.get_node_by_key("repo:dream-num/univer")
        self.assertEqual(node.claims[0].source_event_ids, [clone.event_id])

    def test_emptied_event_can_still_be_purged_by_a_new_rule(self) -> None:
        old = utc_now() - timedelta(days=40)
        self.ingest_secret(timestamp=old, session_id="gammal")
        self.engine.maintain()
        self.assertTrue(files_containing(self.tmp.name, "canarypurge"))  # kunskapen lever kvar i kortet
        self.add_secret_rule()
        self.assertEqual(self.engine.purge_matching_policy(), 1)
        self.assertEqual(files_containing(self.tmp.name, "canarypurge"), [])

    def test_expired_payload_is_cleared_even_when_v1_flagged_the_event(self) -> None:
        """
        I v1 betydde compacted \"destillerad\" och sattes utan att innehållet tömdes. En sådan rad ska
        tömmas när den passerat sin gräns, och flaggan ska aldrig påstå något annat än läget.
        """
        old = utc_now() - timedelta(days=40)
        clone = self.ingest(
            timestamp=old,
            session_id="arbete",
            kind=EventKind.REPO_CLONE,
            url="https://github.com/dream-num/univer",
            content="Klonar https://github.com/dream-num/univer CANARYV1FLAG",
            tags=["canaryv1tag"],
            metadata={"note": "canaryv1meta"},
        )
        conn = self.engine.store._conn
        conn.execute("UPDATE events SET compacted = 1 WHERE event_id = ?", (clone.event_id,))  # som efter v1
        conn.commit()

        self.engine.maintain()
        row = conn.execute("SELECT content, tags_json, metadata_json, compacted FROM events WHERE event_id = ?", (clone.event_id,)).fetchone()
        self.assertEqual(tuple(row), ("", "[]", "{}", 1))

    def test_opening_resets_a_flag_that_claims_more_than_is_true(self) -> None:
        recent = self.ingest()
        conn = self.engine.store._conn
        conn.execute("UPDATE events SET compacted = 1 WHERE event_id = ?", (recent.event_id,))
        conn.execute("PRAGMA user_version = 3")  # databas skapad före rättningen
        conn.commit()
        self.engine.close()
        self.engine = ContextEngine(
            db_path=str(Path(self.tmp.name) / "ctx.sqlite3"), memory_dir=str(Path(self.tmp.name) / "memory")
        )
        row = self.engine.store._conn.execute("SELECT content, compacted FROM events WHERE event_id = ?", (recent.event_id,)).fetchone()
        self.assertEqual(tuple(row), ("vanlig sida om sqlite", 0))

    def test_secure_delete_is_on(self) -> None:
        self.assertEqual(self.engine.store._conn.execute("PRAGMA secure_delete").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
