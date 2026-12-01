# -*- coding: utf-8 -*-
"""
Lager v2 (fas 1c i docs/FORSLAG.md).

Syftestest: varje härledd rad pekar på sina källhändelser, och en v1-databas öppnas utan förlust.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from context_kb import ContextEngine, ContextSourceType, EventKind, RawContextEvent, UsefulnessBreakdown
from context_kb.models import ClaimKind, VerificationStatus, utc_now
from context_kb.store import SQLiteContextKnowledgeStore

# Tabellerna som ändrades mellan v1 och v2, exakt som ContextKB 1.0 skapade dem.
V1_SCHEMA = """
CREATE TABLE events (
    event_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, session_id TEXT NOT NULL, source_type TEXT NOT NULL,
    kind TEXT NOT NULL, app_name TEXT NOT NULL, profile_name TEXT, window_title TEXT,
    is_incognito INTEGER NOT NULL DEFAULT 0, url TEXT, workspace TEXT, content TEXT, actor TEXT, language TEXT,
    tags_json TEXT, metadata_json TEXT, compacted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE episodes (
    episode_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    title TEXT NOT NULL, apps_json TEXT NOT NULL, entities_json TEXT NOT NULL, steps_json TEXT NOT NULL,
    compact_summary TEXT NOT NULL, token_estimate INTEGER NOT NULL
);
CREATE TABLE knowledge_nodes (
    node_id TEXT PRIMARY KEY, canonical_key TEXT UNIQUE NOT NULL, title TEXT NOT NULL, node_type TEXT NOT NULL,
    summary TEXT, facts_json TEXT NOT NULL, open_questions_json TEXT NOT NULL, related_urls_json TEXT NOT NULL,
    sources_seen_json TEXT NOT NULL, sessions_seen_json TEXT NOT NULL, tags_json TEXT NOT NULL,
    verification_status TEXT NOT NULL, occurrence_count INTEGER NOT NULL, decision_mentions INTEGER NOT NULL,
    retrieval_hits INTEGER NOT NULL DEFAULT 0, helpful_votes INTEGER NOT NULL, unhelpful_votes INTEGER NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, usefulness_json TEXT NOT NULL, usefulness_score REAL NOT NULL,
    tier TEXT NOT NULL DEFAULT 'ephemeral', is_evergreen INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE knowledge_edges (
    edge_id TEXT PRIMARY KEY, source_node_id TEXT NOT NULL, target_node_id TEXT NOT NULL, relation TEXT NOT NULL,
    weight REAL NOT NULL, evidence_json TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(source_node_id, target_node_id, relation)
);
CREATE VIRTUAL TABLE fts_nodes USING fts5(node_id UNINDEXED, title, canonical_key, summary, facts, tags);
"""

TS = "2026-11-20T10:00:00+00:00"
SEEN_TEXT = "Tittar på https://github.com/dream-num/univer"
CLONE_TEXT = "Klonar https://github.com/dream-num/univer för utvärdering"
QUESTION_TEXT = "Vad kan univer användas till?"


def build_v1_database(path: str, steps_json: str | None = None) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    for event_id, source, kind, app, content in (
        ("evt_a", "browser", "repo_explore", "chrome", SEEN_TEXT),
        ("evt_b", "ide", "repo_clone", "devin_ide", CLONE_TEXT),
        ("evt_c", "chat_agent", "agent_ask", "ask_agent", QUESTION_TEXT),
    ):
        conn.execute(
            "INSERT INTO events (event_id, timestamp, session_id, source_type, kind, app_name, content, actor, tags_json, metadata_json) "
            "VALUES (?, ?, 's', ?, ?, ?, ?, 'user', '[]', '{}')",
            (event_id, TS, source, kind, app, content),
        )
    steps = steps_json or json.dumps(
        [
            {"timestamp": TS, "heading": "Undersöker repo (chrome)", "detail": SEEN_TEXT, "app_name": "chrome", "url": None, "event_id": "evt_a"},
            {"timestamp": TS, "heading": "Klonar repo (devin_ide)", "detail": CLONE_TEXT, "app_name": "devin_ide", "url": None, "event_id": "evt_b"},
        ]
    )
    conn.execute(
        "INSERT INTO episodes VALUES ('ep_1', 's', ?, ?, 'dream-num/univer', '[\"chrome\"]', '[\"dream-num/univer\"]', ?, 'sammanfattning', 10)",
        (TS, TS, steps),
    )
    usefulness = UsefulnessBreakdown().model_dump_json()
    node_sql = (
        "INSERT INTO knowledge_nodes VALUES (?, ?, ?, ?, ?, ?, ?, '[]', '[\"chrome\"]', '[\"s\"]', '[]', 'observed', "
        "2, 1, 0, 0, 0, ?, ?, ?, 0.5, 'active', 0)"
    )
    conn.execute(
        node_sql,
        (
            "node_u", "repo:dream-num/univer", "dream-num/univer", "repository", SEEN_TEXT,
            json.dumps([f"[repo_clone@devin_ide] {CLONE_TEXT}", "fri text utan mönster"]),
            json.dumps([QUESTION_TEXT, "Fråga utan händelse"]),
            TS, TS, usefulness,
        ),
    )
    conn.execute(
        node_sql,
        ("node_p", "project:context_studio", "context_studio", "project", "text utan känd händelse", "[]", "[]", TS, TS, usefulness),
    )
    conn.execute(
        "INSERT INTO knowledge_edges VALUES ('edge_1', 'node_p', 'node_u', 'CO_OCCURRED_IN_EVENT', 3.2, '[\"evt_a\", \"evt_b\"]', ?)", (TS,)
    )
    conn.execute("INSERT INTO knowledge_edges VALUES ('edge_2', 'node_u', 'node_p', 'CO_OCCURRED_IN_EVENT', 1.0, '[]', ?)", (TS,))
    # En kant av det slag som v1 satte efter händelsetyp på hela episoden. Den påstår mer än någon händelse visar.
    conn.execute("INSERT INTO knowledge_edges VALUES ('edge_3', 'node_p', 'node_u', 'SELECTED_FOR_CLONE', 1.6, '[\"evt_a\"]', ?)", (TS,))
    conn.execute("UPDATE events SET url = 'https://example.com/doc', tags_json = '[\"spreadsheet\"]' WHERE event_id = 'evt_a'")
    # Som i en riktig v1-databas: varje händelse som rörde kortet lade sin app på det och bar dess adress.
    conn.execute("UPDATE events SET url = 'https://github.com/dream-num/univer' WHERE event_id IN ('evt_b', 'evt_c')")
    conn.execute(
        "UPDATE knowledge_nodes SET sources_seen_json = '[\"chrome\", \"devin_ide\", \"ask_agent\"]' WHERE node_id = 'node_u'"
    )
    conn.execute(
        "UPDATE knowledge_nodes SET related_urls_json = ?, tags_json = ? WHERE node_id = 'node_u'",
        (json.dumps(["https://github.com/dream-num/univer", "https://example.com/doc"]), json.dumps(["spreadsheet", "utan-källa"])),
    )
    conn.execute(
        "INSERT INTO fts_nodes (node_id, title, canonical_key, summary, facts, tags) VALUES ('node_u', 'dream-num/univer', 'repo:dream-num/univer', ?, '', '')",
        (SEEN_TEXT,),
    )
    conn.commit()
    conn.close()


def columns(conn: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


class TestMigrationFromV1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "ctx.sqlite3")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_v1_database_opens_without_loss(self) -> None:
        build_v1_database(self.path)
        store = SQLiteContextKnowledgeStore(self.path)
        try:
            self.assertEqual(store.schema_version(), store.SCHEMA_VERSION)
            self.assertNotIn("steps_json", columns(store._conn, "episodes"))
            self.assertFalse({"facts_json", "related_urls_json", "tags_json"} & columns(store._conn, "knowledge_nodes"))
            self.assertIn("source_event_id", columns(store._conn, "communication_debt"))
            self.assertNotIn("evidence_json", columns(store._conn, "knowledge_edges"))
            self.assertEqual(store.get_stats()["events"], 3)

            episode = store.get_latest_episode("s")
            self.assertEqual([s.event_ids for s in episode.steps], [["evt_a"], ["evt_b"]])
            self.assertEqual([s.detail for s in episode.steps], [SEEN_TEXT, CLONE_TEXT])
            self.assertEqual([s.entities for s in episode.steps], [None, None])  # okänt för v1-steg

            node = store.get_node_by_key("repo:dream-num/univer")
            claims = {(c.kind, c.text): c.source_event_ids for c in node.claims}
            self.assertEqual(claims[(ClaimKind.SEEN, SEEN_TEXT)], ["evt_a"])
            self.assertEqual(claims[(ClaimKind.STATUS, CLONE_TEXT)], ["evt_b"])
            self.assertEqual(claims[(ClaimKind.QUESTION, QUESTION_TEXT)], ["evt_c"])
            # Text som inte går att spåra till en händelse behålls och märks som äldre material.
            self.assertEqual(claims[(ClaimKind.STATE, "fri text utan mönster")], ["legacy:node_u"])
            self.assertEqual(claims[(ClaimKind.QUESTION, "Fråga utan händelse")], ["legacy:node_u"])
            self.assertEqual(node.summary, SEEN_TEXT)
            self.assertEqual(len(node.facts), 2)
            self.assertEqual(node.open_questions, [QUESTION_TEXT, "Fråga utan händelse"])
            self.assertEqual(node.occurrence_count, 2)
            # Adresser och taggar har blivit påståenden; repots egen adress följer av namnet.
            self.assertEqual(node.related_urls, ["https://github.com/dream-num/univer", "https://example.com/doc"])
            self.assertEqual(claims[(ClaimKind.URL, "https://example.com/doc")], ["evt_a"])
            self.assertNotIn((ClaimKind.URL, "https://github.com/dream-num/univer"), claims)
            self.assertEqual(node.tags, ["spreadsheet", "utan-källa"])
            self.assertEqual(claims[(ClaimKind.TAG, "spreadsheet")], ["evt_a"])
            self.assertEqual(claims[(ClaimKind.TAG, "utan-källa")], ["legacy:node_u"])

            project = store.get_node_by_key("project:context_studio")
            self.assertEqual(project.summary, "text utan känd händelse")
            self.assertEqual(project.claims[0].source_event_ids, ["legacy:node_p"])

            edges = {r["edge_id"]: r["weight"] for r in store._conn.execute("SELECT edge_id, weight FROM knowledge_edges")}
            self.assertEqual(edges, {"edge_1": 3.2, "edge_2": 1.0})  # edge_3 påstod en kloning som ingen händelse visade
            sources = sorted(tuple(r) for r in store._conn.execute("SELECT edge_id, event_id, weight FROM edge_sources"))
            self.assertEqual(sources, [("edge_1", "evt_a", 1.6), ("edge_1", "evt_b", 1.6), ("edge_2", "legacy:edge_2", 1.0)])

            self.assertEqual([n.canonical_key for n in store.search_nodes("univer")], ["repo:dream-num/univer"])
            claims_before = store.get_stats()["claims"]
        finally:
            store.close()

        # Att öppna igen migrerar ingenting en andra gång.
        again = SQLiteContextKnowledgeStore(self.path)
        try:
            self.assertEqual(again.get_stats()["claims"], claims_before)
        finally:
            again.close()

    def test_engine_keeps_working_on_migrated_database(self) -> None:
        build_v1_database(self.path)
        engine = ContextEngine(db_path=self.path, memory_dir=str(Path(self.tmp.name) / "memory"))
        try:
            res = engine.ingest_sync(
                RawContextEvent(
                    session_id="ny",
                    source_type=ContextSourceType.IDE,
                    kind=EventKind.REPO_CLONE,
                    app_name="devin_ide",
                    url="https://github.com/dream-num/univer",
                    content=CLONE_TEXT,
                )
            )
            self.assertTrue(res.accepted, res.errors)
            self.assertEqual(res.errors, [])
            node = engine.store.get_node_by_key("repo:dream-num/univer")
            status = next(c for c in node.claims if c.kind == ClaimKind.STATUS)
            self.assertEqual(status.source_event_ids, ["evt_b", res.event_id])  # samma påstående, en källa till
            self.assertEqual(node.occurrence_count, 3)
        finally:
            engine.close()

    def test_identical_text_in_two_projects_keeps_separate_sources(self) -> None:
        """
        Två projekt med ordagrant samma händelsetext får var sin källa. Rensas det ena projektets
        händelse står det andra projektets kort orört.
        """
        build_v1_database(self.path)
        conn = sqlite3.connect(self.path)
        usefulness = UsefulnessBreakdown().model_dump_json()
        for suffix, session, stamp in (("a", "sess_a", "2026-11-21T09:00:00+00:00"), ("b", "sess_b", "2026-11-22T09:00:00+00:00")):
            conn.execute(
                "INSERT INTO events (event_id, timestamp, session_id, source_type, kind, app_name, workspace, content, actor, tags_json, metadata_json) "
                "VALUES (?, ?, ?, 'ide', 'code_context', 'vscode', ?, 'Kör testerna', 'user', '[]', '{}')",
                (f"evt_same_{suffix}", stamp, session, f"proj_{suffix}"),
            )
            conn.execute(
                "INSERT INTO knowledge_nodes VALUES (?, ?, ?, 'project', 'Kör testerna', ?, '[]', '[]', '[\"vscode\"]', ?, '[]', 'observed', "
                "1, 0, 0, 0, 0, ?, ?, ?, 0.5, 'active', 0)",
                (
                    f"node_{suffix}", f"project:proj_{suffix}", f"proj_{suffix}",
                    json.dumps(["[code_context@vscode] Kör testerna"]), json.dumps([session]), stamp, stamp, usefulness,
                ),
            )
        # Ett tredje kort där två händelser passar lika bra: källan lämnas okänd hellre än gissad.
        for n in (1, 2):
            conn.execute(
                "INSERT INTO events (event_id, timestamp, session_id, source_type, kind, app_name, workspace, content, actor, tags_json, metadata_json) "
                "VALUES (?, '2026-11-23T09:00:00+00:00', 'sess_c', 'ide', 'note', 'vscode', 'proj_c', 'Tvetydig text', 'user', '[]', '{}')",
                (f"evt_twin_{n}",),
            )
        conn.execute(
            "INSERT INTO knowledge_nodes VALUES ('node_c', 'project:proj_c', 'proj_c', 'project', 'Tvetydig text', '[]', '[]', '[]', "
            "'[\"vscode\"]', '[\"sess_c\"]', '[]', 'observed', 2, 0, 0, 0, 0, '2026-11-23T09:00:00+00:00', '2026-11-23T09:00:00+00:00', ?, 0.5, 'active', 0)",
            (usefulness,),
        )
        conn.commit()
        conn.close()

        store = SQLiteContextKnowledgeStore(self.path)
        try:
            for suffix in ("a", "b"):
                node = store.get_node_by_key(f"project:proj_{suffix}")
                self.assertEqual({c.kind: c.source_event_ids for c in node.claims},
                                 {ClaimKind.SEEN: [f"evt_same_{suffix}"], ClaimKind.STATE: [f"evt_same_{suffix}"]})
            self.assertEqual(store.get_node_by_key("project:proj_c").claims[0].source_event_ids, ["legacy:node_c"])

            store.purge_events(["evt_same_a"])
            self.assertIsNone(store.get_node_by_key("project:proj_a"))
            survivor = store.get_node_by_key("project:proj_b")
            self.assertEqual(survivor.summary, "Kör testerna")
            self.assertEqual(len(survivor.claims), 2)
        finally:
            store.close()

    def test_failed_migration_leaves_v1_untouched(self) -> None:
        build_v1_database(self.path, steps_json="{trasig json")
        with self.assertRaises(Exception):
            SQLiteContextKnowledgeStore(self.path)
        conn = sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertIn("steps_json", columns(conn, "episodes"))
            self.assertIn("facts_json", columns(conn, "knowledge_nodes"))
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'claims'").fetchone())
        finally:
            conn.close()


class StoreV2TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = ContextEngine(
            db_path=str(Path(self.tmp.name) / "ctx.sqlite3"), memory_dir=str(Path(self.tmp.name) / "memory")
        )
        self.t0 = utc_now() - timedelta(minutes=10)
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
            kind=EventKind.REPO_EXPLORE,
            app_name="chrome",
            url="https://github.com/dream-num/univer",
            content="Tittar på univer",
        )
        base.update(overrides)
        res = self.engine.ingest_sync(RawContextEvent(**base))
        self.assertTrue(res.accepted, res.errors)
        self.assertEqual(res.errors, [])
        return res

    def scalar(self, sql: str) -> int:
        return int(self.engine.store._conn.execute(sql).fetchone()[0])


class TestProvenance(StoreV2TestCase):
    def test_fresh_database_has_current_schema(self) -> None:
        self.assertEqual(self.engine.store.get_stats()["schema_version"], SQLiteContextKnowledgeStore.SCHEMA_VERSION)

    def test_every_derived_row_points_to_stored_events(self) -> None:
        self.ingest(content="Går in på https://github.com/meta/astryx och https://github.com/dream-num/univer", tags=["spreadsheet"])
        self.ingest(source_type=ContextSourceType.CHAT_AGENT, kind=EventKind.AGENT_ASK, app_name="ask_agent", content="Vad kan dream-num/univer användas till?")
        self.ingest(source_type=ContextSourceType.IDE, kind=EventKind.REPO_CLONE, app_name="devin_ide", workspace="context_studio", content="Klonar https://github.com/dream-num/univer")

        self.assertGreater(self.scalar("SELECT COUNT(*) FROM claims"), 0)
        self.assertGreater(self.scalar("SELECT COUNT(*) FROM knowledge_edges"), 0)
        for table, key, link in (
            ("claims", "claim_id", "claim_sources"),
            ("episode_steps", "step_id", "step_events"),
            ("knowledge_edges", "edge_id", "edge_sources"),
        ):
            orphans = self.scalar(f"SELECT COUNT(*) FROM {table} t WHERE NOT EXISTS (SELECT 1 FROM {link} l WHERE l.{key} = t.{key})")
            self.assertEqual(orphans, 0, table)
            dangling = self.scalar(f"SELECT COUNT(*) FROM {link} l WHERE NOT EXISTS (SELECT 1 FROM events e WHERE e.event_id = l.event_id)")
            self.assertEqual(dangling, 0, link)
        mismatched = self.scalar(
            "SELECT COUNT(*) FROM knowledge_edges e WHERE ABS(e.weight - (SELECT SUM(weight) FROM edge_sources s WHERE s.edge_id = e.edge_id)) > 1e-9"
        )
        self.assertEqual(mismatched, 0)

    def test_one_claim_per_event_and_card(self) -> None:
        self.ingest()
        self.ingest(source_type=ContextSourceType.CHAT_AGENT, kind=EventKind.AGENT_ASK, app_name="ask_agent", content="Vad är univer?")
        clone = self.ingest(source_type=ContextSourceType.IDE, kind=EventKind.REPO_CLONE, app_name="devin_ide", content="Klonar https://github.com/dream-num/univer")
        node = self.engine.store.get_node_by_key("repo:dream-num/univer")
        self.assertEqual([c.kind for c in node.claims], [ClaimKind.SEEN, ClaimKind.QUESTION, ClaimKind.STATUS])
        self.assertEqual(node.claims[2].source_event_ids, [clone.event_id])
        self.assertEqual(node.summary, "Tittar på univer")
        self.assertEqual(node.facts, ["[status] Klonar https://github.com/dream-num/univer"])
        self.assertEqual(node.open_questions, ["Vad är univer?"])

    def test_edges_only_say_what_the_event_shows(self) -> None:
        """
        Ett repo som bara skymtats i samma episod får aldrig en kant som säger att det klonats.
        Klonen ger en kant mellan just det klonade repot och projektet, och följden mellan steg
        går från föregående stegs främsta kort till detta stegs.
        """
        self.ingest(content="Går in på https://github.com/meta/astryx", url="https://github.com/meta/astryx")
        self.ingest(
            source_type=ContextSourceType.IDE, kind=EventKind.REPO_CLONE, app_name="devin_ide", workspace="context_studio",
            content="Klonar https://github.com/dream-num/univer",
        )
        store = self.engine.store
        ids = {key: store.get_node_by_key(key).node_id for key in ("repo:meta/astryx", "repo:dream-num/univer", "project:context_studio")}
        names = {v: k for k, v in ids.items()}
        edges = sorted(
            (names[r["source_node_id"]], r["relation"], names[r["target_node_id"]])
            for r in store._conn.execute("SELECT source_node_id, relation, target_node_id FROM knowledge_edges")
        )
        co_pair = tuple(sorted([ids["repo:dream-num/univer"], ids["project:context_studio"]]))
        self.assertEqual(
            edges,
            sorted([
                (names[co_pair[0]], "CO_OCCURRED_IN_EVENT", names[co_pair[1]]),
                ("repo:dream-num/univer", "CLONED_INTO", "project:context_studio"),
                ("repo:meta/astryx", "FOLLOWED_BY", "repo:dream-num/univer"),
            ]),
        )
        steps = store.get_latest_episode("s").steps
        self.assertEqual([s.primary_key for s in steps], ["repo:meta/astryx", "repo:dream-num/univer"])

    def test_urls_tags_step_entities_and_debts_carry_their_event(self) -> None:
        res = self.ingest(
            source_type=ContextSourceType.IDE,
            kind=EventKind.AGENT_HANDOFF,
            app_name="devin_ide",
            actor="agent:planner",
            workspace="context_studio",
            url="https://example.com/plan",
            tags=["handoff"],
            content="Följ planen och se README som vanligt.",
            metadata={"target_actor": "agent:coder", "artifact_lines": 300},
        )
        node = self.engine.store.get_node_by_key("project:context_studio")
        by_kind = {c.kind: c for c in node.claims}
        self.assertEqual(node.related_urls, ["https://example.com/plan"])
        self.assertEqual(by_kind[ClaimKind.URL].source_event_ids, [res.event_id])
        self.assertEqual(node.tags, ["handoff"])
        self.assertEqual(by_kind[ClaimKind.TAG].source_event_ids, [res.event_id])

        step = self.engine.store.get_latest_episode("s").steps[-1]
        self.assertEqual(step.entities, ["handoff", "context_studio"])

        debt = self.engine.store.get_open_comm_debt()[0]
        self.assertEqual(debt.source_event_id, res.event_id)

    def test_repeated_sighting_adds_a_source_and_sightings_are_capped(self) -> None:
        first = self.ingest()
        second = self.ingest()
        node = self.engine.store.get_node_by_key("repo:dream-num/univer")
        self.assertEqual(len(node.claims), 1)
        self.assertEqual(node.claims[0].source_event_ids, [first.event_id, second.event_id])

        for i in range(25):
            self.ingest(content=f"Tittar på univer, sida {i}")
        node = self.engine.store.get_node_by_key("repo:dream-num/univer")
        seen = [c for c in node.claims if c.kind == ClaimKind.SEEN]
        self.assertEqual(len(seen), 20)
        self.assertEqual(seen[0].text, "Tittar på univer")  # första iakttagelsen står kvar
        self.assertEqual(seen[-1].text, "Tittar på univer, sida 24")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM claims WHERE node_id = '" + node.node_id + "'"), 20)


class TestEpistemicStatus(StoreV2TestCase):
    def node(self):
        return self.engine.store.get_node_by_key("project:p7")

    def test_agent_claims_stay_claims(self) -> None:
        self.ingest(source_type=ContextSourceType.CHAT_AGENT, kind=EventKind.DECISION, app_name="agent", actor="agent:planner", workspace="p7", url=None, content="Vi använder Redis som kö")
        self.assertEqual(self.node().verification_status, VerificationStatus.AGENT_CLAIMED)
        self.assertEqual(self.node().claims[0].status, VerificationStatus.AGENT_CLAIMED)

        # En agents klon lyfter ingenting.
        self.ingest(source_type=ContextSourceType.IDE, kind=EventKind.REPO_CLONE, app_name="git_watcher", actor="agent:coder", workspace="p7", url=None, content="klon av agent")
        self.assertEqual(self.node().verification_status, VerificationStatus.AGENT_CLAIMED)

        # Din egen handling gör det.
        self.ingest(source_type=ContextSourceType.IDE, kind=EventKind.REPO_CLONE, app_name="git_watcher", workspace="p7", url=None, content="klon av mig")
        node = self.node()
        self.assertEqual(node.verification_status, VerificationStatus.OBSERVED)
        self.assertEqual(
            [c.status for c in node.claims],
            [VerificationStatus.AGENT_CLAIMED, VerificationStatus.AGENT_CLAIMED, VerificationStatus.OBSERVED],
        )

    def test_confirmed_is_never_downgraded(self) -> None:
        self.ingest(source_type=ContextSourceType.IDE, kind=EventKind.DECISION, app_name="ide", workspace="p7", url=None, content="Vi använder Redis som kö")
        self.engine.record_feedback("project:p7", helpful=True, confirm_fact=True)
        self.ingest(source_type=ContextSourceType.IDE, kind=EventKind.REPO_CLONE, app_name="git_watcher", actor="agent:coder", workspace="p7", url=None, content="klon av agent")
        self.ingest(source_type=ContextSourceType.IDE, kind=EventKind.REPO_CLONE, app_name="git_watcher", workspace="p7", url=None, content="klon av mig")
        node = self.node()
        self.assertEqual(node.verification_status, VerificationStatus.USER_CONFIRMED)
        self.assertEqual(node.claims[0].status, VerificationStatus.USER_CONFIRMED)


if __name__ == "__main__":
    unittest.main()
