# -*- coding: utf-8 -*-
"""
Lokal SQLite + WAL + FTS5 kontextdatabas och kunskapsgraf (schema v2).

Varje härledd rad pekar på händelserna den bygger på: episodsteg via ``step_events``, påståenden via
``claim_sources`` och kanter via ``edge_sources``. En kants vikt är summan av dess källors vikter.

All sökning har deterministisk ordning (tie-breakers på canonical_key/timestamp) så att
samma databas + samma fråga alltid ger exakt samma resultat.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .migrations import V2_TABLES_SQL, migrate_v1_to_v2
from .models import (
    GENERATED_SESSION_RE,
    MAX_SOURCES_PER_CLAIM,
    Claim,
    ClaimKind,
    CommunicationDebtRecord,
    ContextSourceType,
    Episode,
    EpisodeStep,
    EventKind,
    KnowledgeEdge,
    KnowledgeNode,
    NodeType,
    RawContextEvent,
    UsefulnessBreakdown,
    VerificationStatus,
    estimate_tokens,
    utc_now,
)
from .policy import CapturePolicy
from .resilience import ResilienceGuard


STOPWORDS = frozenset({
    "och", "att", "det", "som", "är", "en", "ett", "på", "för", "med", "av", "till",
    "den", "har", "om", "var", "vad", "kan", "ska", "jag", "inte", "eller", "från",
    "the", "is", "and", "to", "of", "in", "that", "it", "with", "for", "on", "are",
    "as", "be", "this", "what", "how", "can", "from", "about", "into",
})


def extract_search_tokens(query: str) -> List[str]:
    """Deterministisk tokenisering som även delar owner/repo och hyphen-ord."""
    raw = re.findall(r"[A-Za-z0-9åäöÅÄÖ_./-]{2,}", query or "")
    tokens: List[str] = []
    for tok in raw:
        cleaned = tok.strip(".,;:!?()[]{}\"'").lower()
        if len(cleaned) < 2 or cleaned in STOPWORDS:
            continue
        parts = [p for p in re.split(r"[/._-]+", cleaned) if len(p) >= 2 and p not in STOPWORDS]
        tokens.extend(parts or [cleaned])
    return list(dict.fromkeys(tokens))[:12]


# En kant behåller sina senaste källhändelser. Vikten är summan av dem och har därmed ett tak.
MAX_SOURCES_PER_EDGE = 50


def _transactional(func):
    """Kör metoden i lagrets transaktion: allt eller inget, även när den anropar andra skrivande metoder."""

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        with self._transaction():
            return func(self, *args, **kwargs)

    return wrapper


class SQLiteContextKnowledgeStore:
    """Lokal, ACID-säker SQLite-lagring med FTS5-index och grafkanter."""

    SCHEMA_SQL = """
    PRAGMA journal_mode = WAL;
    PRAGMA foreign_keys = ON;

    CREATE TABLE IF NOT EXISTS events (
        event_id TEXT PRIMARY KEY,
        timestamp TEXT NOT NULL,
        session_id TEXT NOT NULL,
        source_type TEXT NOT NULL,
        kind TEXT NOT NULL,
        app_name TEXT NOT NULL,
        profile_name TEXT,
        window_title TEXT,
        is_incognito INTEGER NOT NULL DEFAULT 0,
        url TEXT,
        workspace TEXT,
        content TEXT,
        actor TEXT,
        language TEXT,
        tags_json TEXT,
        metadata_json TEXT,
        compacted INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp DESC);
    CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, timestamp DESC);

    CREATE TABLE IF NOT EXISTS episodes (
        episode_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        title TEXT NOT NULL,
        apps_json TEXT NOT NULL,
        entities_json TEXT NOT NULL,
        compact_summary TEXT NOT NULL,
        token_estimate INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_episodes_updated ON episodes(updated_at DESC);

    CREATE TABLE IF NOT EXISTS knowledge_nodes (
        node_id TEXT PRIMARY KEY,
        canonical_key TEXT UNIQUE NOT NULL,
        title TEXT NOT NULL,
        node_type TEXT NOT NULL,
        sources_seen_json TEXT NOT NULL,
        sessions_seen_json TEXT NOT NULL,
        verification_status TEXT NOT NULL,
        occurrence_count INTEGER NOT NULL,
        decision_mentions INTEGER NOT NULL,
        retrieval_hits INTEGER NOT NULL DEFAULT 0,
        helpful_votes INTEGER NOT NULL,
        unhelpful_votes INTEGER NOT NULL,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        usefulness_json TEXT NOT NULL,
        usefulness_score REAL NOT NULL,
        tier TEXT NOT NULL DEFAULT 'ephemeral',
        is_evergreen INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_nodes_score ON knowledge_nodes(usefulness_score DESC, last_seen DESC);
    CREATE INDEX IF NOT EXISTS idx_nodes_type ON knowledge_nodes(node_type);

    CREATE TABLE IF NOT EXISTS knowledge_edges (
        edge_id TEXT PRIMARY KEY,
        source_node_id TEXT NOT NULL,
        target_node_id TEXT NOT NULL,
        relation TEXT NOT NULL,
        weight REAL NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(source_node_id, target_node_id, relation)
    );
    CREATE INDEX IF NOT EXISTS idx_edges_src ON knowledge_edges(source_node_id);
    CREATE INDEX IF NOT EXISTS idx_edges_tgt ON knowledge_edges(target_node_id);

    CREATE TABLE IF NOT EXISTS communication_debt (
        debt_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        workspace TEXT NOT NULL,
        source_actor TEXT NOT NULL,
        target_actor TEXT NOT NULL,
        artifact_ref TEXT NOT NULL,
        artifact_estimated_lines INTEGER NOT NULL,
        expected_read_coverage REAL NOT NULL,
        estimated_unread_lines INTEGER NOT NULL DEFAULT 0,
        implicit_assumptions_json TEXT NOT NULL,
        unanchored_references_json TEXT NOT NULL,
        missing_dod_json TEXT NOT NULL,
        debt_score REAL NOT NULL,
        verdict TEXT NOT NULL DEFAULT 'PASS',
        risk_reasons_json TEXT NOT NULL,
        required_fixes_json TEXT NOT NULL,
        resolved INTEGER NOT NULL DEFAULT 0,
        source_event_id TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_debt_open ON communication_debt(resolved, debt_score DESC);

    CREATE TABLE IF NOT EXISTS collector_state (
        collector TEXT NOT NULL,
        state_key TEXT NOT NULL,
        state_value TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (collector, state_key)
    );

    CREATE TABLE IF NOT EXISTS capture_policy_state (
        policy_key TEXT PRIMARY KEY,
        policy_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE VIRTUAL TABLE IF NOT EXISTS fts_nodes USING fts5(
        node_id UNINDEXED,
        title,
        canonical_key,
        summary,
        facts,
        tags
    );

    CREATE VIRTUAL TABLE IF NOT EXISTS fts_episodes USING fts5(
        episode_id UNINDEXED,
        title,
        entities,
        compact_summary
    );
    """ + V2_TABLES_SQL

    # v6: insamlare har ett minne mellan starter (collector_state). Nycklar och värden är kontrollsummor,
    #     så tabellen bär ingen fångad text.
    # v5: steg bär nyckeln till sitt främsta kort, och kanter skapas bara för det händelsen visar.
    #     Äldre kanter som påstod mer än så (relationen sattes efter händelsetyp på hela episoden) tas bort.
    # v4: flaggan events.compacted betyder "innehållet tömt" och ingenting annat.
    # v3: FTS-raderna har ett radnummer härlett ur kortets eller episodens id, så att en rad kan
    # bytas utan att hela indexet genomsöks.
    SCHEMA_VERSION = 6

    # Relationer från v1–v4 som sattes efter händelsetyp på alla entiteter i episoden. De påstod saker
    # som ingen händelse visade (t.ex. att ett repo som bara skymtats valts för kloning).
    RETIRED_RELATIONS = (
        "SELECTED_FOR_CLONE", "QUERIED_IN_EPISODE", "INFORMED_DECISION", "ALIGNED_WITH_GOAL", "EPISODE_SEQUENCE",
    )

    # En händelse bär innehåll så länge något av de här fälten är ifyllt.
    _HAS_PAYLOAD = "(COALESCE(content, '') != '' OR COALESCE(tags_json, '[]') != '[]' OR COALESCE(metadata_json, '{}') != '{}')"

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        # Händelserna som den senaste rensningen tog bort (för städning av dagsloggen).
        self.last_purged_event_ids: List[str] = []
        self._purge_needles: List[str] = []
        self._tx_depth = 0
        try:
            self._init_schema()
        except Exception:
            self._conn.close()  # lämna aldrig filen låst när en migrering misslyckas
            raise
        # Raderat innehåll skrivs över med nollor, även i FTS-indexen (M2).
        self._conn.execute("PRAGMA secure_delete = ON")
        # WAL + NORMAL: en commit per händelse utan fsync varje gång. Databasen kan aldrig bli korrupt av
        # ett avbrott; vid strömavbrott kan de allra senaste händelserna gå förlorade.
        self._conn.execute("PRAGMA synchronous = NORMAL")
        # Större sidcache och glesare WAL-kontrollpunkter håller intagstiden jämn när databasen växer.
        self._conn.execute("PRAGMA cache_size = -65536")       # 64 MB
        self._conn.execute("PRAGMA wal_autocheckpoint = 4000")  # sidor, ca 16 MB (större gav längre stopp i mätningen)
        self._conn.execute("PRAGMA journal_size_limit = 67108864")
        self._savepoint_seq = 0
        self.fts_secure_delete = True
        for table in ("fts_nodes", "fts_episodes"):
            try:
                self._conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('secure-delete', 1)")
            except sqlite3.OperationalError:  # SQLite äldre än 3.42: compact_storage() städar indexet i stället
                self.fts_secure_delete = False
        self._conn.commit()

    def _init_schema(self) -> None:
        """Skapa en ny databas i aktuell version, eller lyft en äldre dit."""
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version == 0:
            has_v1_tables = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
            ).fetchone()
            version = 1 if has_v1_tables else 0
        if version > self.SCHEMA_VERSION:
            raise RuntimeError(
                f"Databasen har schemaversion {version}, men den här koden förstår högst {self.SCHEMA_VERSION}. "
                "Uppgradera ContextKB."
            )
        if version == 1:
            migrate_v1_to_v2(self._conn)
            version = 2
        self._conn.executescript(self.SCHEMA_SQL)
        if version == 2:
            self._rebuild_fts()
            version = 3
        if version == 3:
            # v4: i v1 betydde compacted "destillerad". Nu betyder flaggan "innehållet tömt", så en rad som
            # fortfarande bär innehåll får den nollställd.
            self._conn.execute("UPDATE events SET compacted = 0 WHERE compacted = 1 AND " + self._HAS_PAYLOAD)
            version = 4
        if version == 4:
            step_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(episode_steps)").fetchall()}
            if "primary_key" not in step_columns:
                self._conn.execute("ALTER TABLE episode_steps ADD COLUMN primary_key TEXT")
            ph = ",".join("?" for _ in self.RETIRED_RELATIONS)
            self._conn.execute(
                f"DELETE FROM edge_sources WHERE edge_id IN (SELECT edge_id FROM knowledge_edges WHERE relation IN ({ph}))",
                self.RETIRED_RELATIONS,
            )
            self._conn.execute(f"DELETE FROM knowledge_edges WHERE relation IN ({ph})", self.RETIRED_RELATIONS)
        self._conn.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")
        self._conn.commit()

    @staticmethod
    def _fts_rowid(identifier: str) -> int:
        """Stabilt radnummer för FTS-raden som hör till ett kort eller en episod."""
        return int(hashlib.sha1(identifier.encode("utf-8")).hexdigest()[:15], 16)

    def _write_node_fts(self, node: KnowledgeNode) -> None:
        rowid = self._fts_rowid(node.node_id)
        self._conn.execute("DELETE FROM fts_nodes WHERE rowid = ?", (rowid,))
        self._conn.execute(
            "INSERT INTO fts_nodes (rowid, node_id, title, canonical_key, summary, facts, tags) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (rowid, node.node_id, node.title, node.canonical_key, node.summary, " ".join(node.facts), " ".join(node.tags)),
        )

    def _write_episode_fts(self, episode: Episode) -> None:
        rowid = self._fts_rowid(episode.episode_id)
        self._conn.execute("DELETE FROM fts_episodes WHERE rowid = ?", (rowid,))
        self._conn.execute(
            "INSERT INTO fts_episodes (rowid, episode_id, title, entities, compact_summary) VALUES (?, ?, ?, ?, ?)",
            (rowid, episode.episode_id, episode.title, " ".join(episode.entities), episode.compact_summary),
        )

    def _rebuild_fts(self) -> None:
        """Bygg om båda FTS-indexen ur korten och episoderna (indexen är härledda och kan alltid återskapas)."""
        self._conn.execute("DELETE FROM fts_nodes")
        self._conn.execute("DELETE FROM fts_episodes")
        for node in self.get_all_nodes():
            self._write_node_fts(node)
        for row in self._conn.execute("SELECT * FROM episodes").fetchall():
            self._write_episode_fts(self._row_to_episode(row))

    @contextmanager
    def _transaction(self):
        """
        Återinträdbar transaktion. Bara det yttersta blocket gör commit eller rollback, så en
        sammansatt operation (t.ex. en rensning) antingen genomförs helt eller inte alls.
        """
        if self._tx_depth == 0 and not self._conn.in_transaction:
            # Tar skrivlåset direkt: två processer mot samma databas väntar på varandra i stället för att krocka.
            self._conn.execute("BEGIN IMMEDIATE")
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self._conn.rollback()
            raise
        else:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self._conn.commit()

    def transaction(self):
        """Publik variant för anropare som vill samla flera skrivningar i en transaktion."""
        return self._transaction()

    @contextmanager
    def savepoint(self):
        """
        Delsteg inom en transaktion. Kastar blocket rullas bara dess egna skrivningar tillbaka;
        det som skrevs före blocket står kvar och den yttre transaktionen fortsätter.
        """
        with self._transaction():
            self._savepoint_seq += 1
            name = f"sp_{self._savepoint_seq}"
            self._conn.execute(f"SAVEPOINT {name}")
            try:
                yield
            except BaseException:
                self._conn.execute(f"ROLLBACK TO {name}")
                self._conn.execute(f"RELEASE {name}")
                raise
            else:
                self._conn.execute(f"RELEASE {name}")

    def latest_generated_session(self) -> Optional[Tuple[str, datetime]]:
        """Senaste sessionen som motorn skapat, och tidpunkten för dess senaste händelse."""
        row = self._conn.execute(
            "SELECT session_id, timestamp FROM events WHERE session_id GLOB 'ses_[0-9a-f]*' ORDER BY timestamp DESC LIMIT 1"
        ).fetchone()
        return (row["session_id"], datetime.fromisoformat(row["timestamp"])) if row else None

    def get_collector_state(self, collector: str, state_key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT state_value FROM collector_state WHERE collector = ? AND state_key = ?", (collector, state_key)
        ).fetchone()
        return row["state_value"] if row else None

    def set_collector_state(self, collector: str, values: Dict[str, str]) -> None:
        with self._transaction():
            self._conn.executemany(
                "INSERT INTO collector_state (collector, state_key, state_value, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(collector, state_key) DO UPDATE SET state_value = excluded.state_value, updated_at = excluded.updated_at",
                [(collector, key, value, utc_now().isoformat()) for key, value in values.items()],
            )

    def find_latest_event_by_url(self, url: str) -> Optional[RawContextEvent]:
        """Senaste lagrade webbläsarhändelsen för adressen, om dess innehåll finns kvar."""
        row = self._conn.execute(
            "SELECT * FROM events WHERE url = ? AND source_type = 'browser' AND compacted = 0 ORDER BY timestamp DESC LIMIT 1",
            (url,),
        ).fetchone()
        return self._row_to_event(row) if row else None

    def update_event_metadata(self, event_id: str, metadata: Dict[str, Any]) -> None:
        with self._transaction():
            self._conn.execute(
                "UPDATE events SET metadata_json = ? WHERE event_id = ?", (json.dumps(metadata, ensure_ascii=False), event_id)
            )

    def resolve_debts_for_artifact(self, artifact_ref: str) -> int:
        """En ny granskning av samma artefakt ersätter de tidigare: äldre öppna skulder för den stängs."""
        with self._transaction():
            return self._conn.execute(
                "UPDATE communication_debt SET resolved = 1 WHERE artifact_ref = ? AND resolved = 0", (artifact_ref,)
            ).rowcount

    def has_event(self, event_id: str) -> bool:
        return self._conn.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,)).fetchone() is not None

    def policy_updated_at(self) -> Optional[str]:
        row = self._conn.execute("SELECT updated_at FROM capture_policy_state WHERE policy_key = 'active'").fetchone()
        return row["updated_at"] if row else None

    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def close(self) -> None:
        self._conn.close()

    # -- Policy --

    def save_policy(self, policy: CapturePolicy) -> None:
        with self._transaction():
            self._conn.execute(
                """
                INSERT INTO capture_policy_state (policy_key, policy_json, updated_at)
                VALUES ('active', ?, ?)
                ON CONFLICT(policy_key) DO UPDATE SET
                    policy_json = excluded.policy_json,
                    updated_at = excluded.updated_at
                """,
                (policy.model_dump_json(), utc_now().isoformat()),
            )

    def load_policy(self) -> Optional[CapturePolicy]:
        row = self._conn.execute(
            "SELECT policy_json FROM capture_policy_state WHERE policy_key = 'active'"
        ).fetchone()
        return CapturePolicy.model_validate_json(row["policy_json"]) if row else None

    # -- Events --

    @ResilienceGuard.retry_sync(max_tries=3)
    def save_event(self, event: RawContextEvent) -> None:
        with self._transaction():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO events (
                    event_id, timestamp, session_id, source_type, kind, app_name,
                    profile_name, window_title, is_incognito, url, workspace,
                    content, actor, language, tags_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.timestamp.isoformat(),
                    event.session_id,
                    event.source_type.value,
                    event.kind.value,
                    event.app_name,
                    event.profile_name,
                    event.window_title,
                    1 if event.is_incognito else 0,
                    event.url,
                    event.workspace,
                    event.content,
                    event.actor,
                    event.language,
                    json.dumps(event.tags, ensure_ascii=False),
                    json.dumps(event.metadata, ensure_ascii=False),
                ),
            )

    def get_latest_event(self, session_id: str) -> Optional[RawContextEvent]:
        row = self._conn.execute(
            "SELECT * FROM events WHERE session_id = ? ORDER BY timestamp DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return self._row_to_event(row) if row else None

    def get_all_events(self, limit: int = 5000) -> List[RawContextEvent]:
        rows = self._conn.execute(
            "SELECT * FROM events ORDER BY timestamp DESC LIMIT ?", (limit,)
        ).fetchall()
        return [self._row_to_event(r) for r in reversed(rows)]

    def iter_event_batches(self, batch_size: int = 2000):
        """Alla lagrade händelser, äldst först, i omgångar. Ingen övre gräns."""
        last_ts, last_id = "", ""
        while True:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE (timestamp, event_id) > (?, ?) ORDER BY timestamp ASC, event_id ASC LIMIT ?",
                (last_ts, last_id, batch_size),
            ).fetchall()
            if not rows:
                return
            yield [self._row_to_event(r) for r in rows]
            last_ts, last_id = rows[-1]["timestamp"], rows[-1]["event_id"]

    # -- Episodes --

    @ResilienceGuard.retry_sync(max_tries=3)
    def upsert_episode(self, episode: Episode) -> None:
        with self._transaction():
            self._conn.execute(
                """
                INSERT INTO episodes (
                    episode_id, session_id, started_at, updated_at, title,
                    apps_json, entities_json, compact_summary, token_estimate
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    started_at = excluded.started_at,
                    updated_at = excluded.updated_at,
                    title = excluded.title,
                    apps_json = excluded.apps_json,
                    entities_json = excluded.entities_json,
                    compact_summary = excluded.compact_summary,
                    token_estimate = excluded.token_estimate
                """,
                (
                    episode.episode_id,
                    episode.session_id,
                    episode.started_at.isoformat(),
                    episode.updated_at.isoformat(),
                    episode.title,
                    json.dumps(episode.apps_involved, ensure_ascii=False),
                    json.dumps(episode.entities, ensure_ascii=False),
                    episode.compact_summary,
                    episode.token_estimate,
                ),
            )
            # Vanligast är att ett steg läggs till sist: då skrivs bara det nya. Annars skrivs stegen om.
            stored_steps = [
                r[0]
                for r in self._conn.execute(
                    "SELECT step_id FROM episode_steps WHERE episode_id = ? ORDER BY position ASC", (episode.episode_id,)
                ).fetchall()
            ]
            keep = len(stored_steps) if [s.step_id for s in episode.steps][: len(stored_steps)] == stored_steps else 0
            if keep == 0 and stored_steps:
                self._conn.execute(
                    "DELETE FROM step_events WHERE step_id IN (SELECT step_id FROM episode_steps WHERE episode_id = ?)",
                    (episode.episode_id,),
                )
                self._conn.execute("DELETE FROM episode_steps WHERE episode_id = ?", (episode.episode_id,))
            for position, step in enumerate(episode.steps):
                if position < keep:
                    continue
                self._conn.execute(
                    "INSERT INTO episode_steps (step_id, episode_id, position, timestamp, heading, detail, app_name, url, entities_json, primary_key) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        step.step_id,
                        episode.episode_id,
                        position,
                        step.timestamp.isoformat(),
                        step.heading,
                        step.detail,
                        step.app_name,
                        step.url,
                        None if step.entities is None else json.dumps(step.entities, ensure_ascii=False),
                        step.primary_key,
                    ),
                )
                for event_id in step.event_ids:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO step_events (step_id, event_id) VALUES (?, ?)", (step.step_id, event_id)
                    )
            self._write_episode_fts(episode)

    def get_latest_episode(self, session_id: str) -> Optional[Episode]:
        row = self._conn.execute(
            "SELECT * FROM episodes WHERE session_id = ? ORDER BY updated_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return self._row_to_episode(row) if row else None

    def get_recent_episodes(
        self,
        minutes: int = 30,
        session_id: Optional[str] = None,
        reference_time: Optional[datetime] = None,
    ) -> List[Episode]:
        cutoff = ((reference_time or utc_now()) - timedelta(minutes=minutes)).isoformat()
        if session_id:
            rows = self._conn.execute(
                "SELECT * FROM episodes WHERE session_id = ? AND updated_at >= ? ORDER BY started_at ASC, episode_id ASC",
                (session_id, cutoff),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM episodes WHERE updated_at >= ? ORDER BY started_at ASC, episode_id ASC",
                (cutoff,),
            ).fetchall()
        return [self._row_to_episode(r) for r in rows]

    # -- Knowledge Nodes & Graph --

    def get_node_by_key(self, canonical_key: str, with_sources: bool = True) -> Optional[KnowledgeNode]:
        """
        Läs ett kort. Med ``with_sources=False`` läses påståendena utan sina källhändelser, vilket
        intaget använder: det lägger bara till, och ett nav kan bära hundratals källrader.
        """
        row = self._conn.execute("SELECT * FROM knowledge_nodes WHERE canonical_key = ?", (canonical_key,)).fetchone()
        if row is None:
            return None
        return self._row_to_node(row, self._load_claims([row["node_id"]], with_sources=with_sources)[row["node_id"]])

    def get_node_ref(self, canonical_key: str) -> Optional[sqlite3.Row]:
        """Bara kortets id (``.node_id`` via ``row['node_id']``), utan att läsa påståenden. None om kortet saknas."""
        return self._conn.execute(
            "SELECT node_id FROM knowledge_nodes WHERE canonical_key = ?", (canonical_key,)
        ).fetchone()

    def get_all_nodes(self) -> List[KnowledgeNode]:
        rows = self._conn.execute("SELECT * FROM knowledge_nodes ORDER BY canonical_key ASC").fetchall()
        claims = self._load_claims([r["node_id"] for r in rows])
        return [self._row_to_node(r, claims[r["node_id"]]) for r in rows]

    def _load_claims(self, node_ids: Sequence[str], with_sources: bool = True) -> Dict[str, List[Claim]]:
        """Läs påståenden (och, om så begärs, deras källor) för flera kort i få frågor."""
        out: Dict[str, List[Claim]] = {nid: [] for nid in node_ids}
        ids = list(out.keys())
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            sources: Dict[str, List[str]] = {}
            if with_sources:
                # CROSS JOIN låser ordningen: först kortets påståenden (index), sedan deras källor (primärnyckel).
                # Utan det kan SQLite välja att gå igenom hela claim_sources. Källorna sorteras här i den
                # ordning de lades till.
                found: Dict[str, List[Tuple[int, str]]] = {}
                for row in self._conn.execute(
                    f"SELECT cs.claim_id, cs.event_id, cs.rowid AS rid FROM claims c CROSS JOIN claim_sources cs "
                    f"ON cs.claim_id = c.claim_id WHERE c.node_id IN ({ph})",
                    chunk,
                ):
                    found.setdefault(row["claim_id"], []).append((row["rid"], row["event_id"]))
                sources = {cid: [e for _, e in sorted(items)] for cid, items in found.items()}
            for row in self._conn.execute(
                f"SELECT * FROM claims WHERE node_id IN ({ph}) ORDER BY node_id ASC, position ASC", chunk
            ):
                claim = Claim(
                    claim_id=row["claim_id"],
                    kind=ClaimKind(row["kind"]),
                    text=row["text"],
                    status=VerificationStatus(row["status"]),
                    created_at=datetime.fromisoformat(row["created_at"]),
                    source_event_ids=sources.get(row["claim_id"], []),
                )
                claim._sources_known = with_sources
                out[row["node_id"]].append(claim)
        return out

    def _sync_claims(self, node: KnowledgeNode) -> None:
        """
        Skriv det som ändrats på kortet: nya och ändrade påståenden, nya källor och det som fallit
        för ett tak. Ett påstående behåller sitt löpnummer hela livet och nya får nästa lediga, så
        ordningen är tillkomstordningen och inga andra rader förskjuts.
        """
        conn = self._conn
        existing = {
            row["claim_id"]: (row["text"], row["status"], row["position"])
            for row in conn.execute(
                "SELECT claim_id, text, status, position FROM claims WHERE node_id = ?", (node.node_id,)
            ).fetchall()
        }
        stored_sources: Dict[str, set] = {}
        if any(claim._sources_known and claim.claim_id in existing for claim in node.claims):
            for row in conn.execute(
                "SELECT cs.claim_id, cs.event_id FROM claims c CROSS JOIN claim_sources cs ON cs.claim_id = c.claim_id "
                "WHERE c.node_id = ?",
                (node.node_id,),
            ).fetchall():
                stored_sources.setdefault(row["claim_id"], set()).add(row["event_id"])

        current = set()
        next_position = max((stored[2] for stored in existing.values()), default=-1) + 1
        for claim in node.claims:
            current.add(claim.claim_id)
            stored = existing.get(claim.claim_id)
            if stored is None:
                position = next_position
                next_position += 1
            else:
                position = stored[2]
            if stored is None or stored[:2] != (claim.text, claim.status.value):
                conn.execute(
                    """
                    INSERT INTO claims (claim_id, node_id, kind, text, status, created_at, position)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(claim_id) DO UPDATE SET text = excluded.text, status = excluded.status
                    """,
                    (
                        claim.claim_id,
                        node.node_id,
                        claim.kind.value,
                        claim.text,
                        claim.status.value,
                        claim.created_at.isoformat(),
                        position,
                    ),
                )
            if not claim._sources_known:
                continue  # källorna är inte inlästa; nya källor ligger i kortets kö nedan
            wanted = set(claim.source_event_ids)
            if stored is None or stored_sources.get(claim.claim_id, set()) != wanted:
                for event_id in claim.source_event_ids:
                    conn.execute(
                        "INSERT OR IGNORE INTO claim_sources (claim_id, event_id) VALUES (?, ?)", (claim.claim_id, event_id)
                    )
                if stored is not None:
                    # Källor som påståendet släppt (taket MAX_SOURCES_PER_CLAIM) tas bort även i lagret.
                    ph = ",".join("?" for _ in claim.source_event_ids)
                    conn.execute(
                        f"DELETE FROM claim_sources WHERE claim_id = ? AND event_id NOT IN ({ph})",
                        [claim.claim_id, *claim.source_event_ids],
                    )

        # Källor som köats på påståenden vars källor inte lästs in. Taket hålls här i lagret.
        for claim_id, event_id in node._pending_sources:
            if claim_id not in current:
                continue
            conn.execute("INSERT OR IGNORE INTO claim_sources (claim_id, event_id) VALUES (?, ?)", (claim_id, event_id))
            excess = (
                conn.execute("SELECT COUNT(*) FROM claim_sources WHERE claim_id = ?", (claim_id,)).fetchone()[0]
                - MAX_SOURCES_PER_CLAIM
            )
            if excess > 0:
                conn.execute(
                    "DELETE FROM claim_sources WHERE rowid IN "
                    "(SELECT rowid FROM claim_sources WHERE claim_id = ? ORDER BY rowid ASC LIMIT ?)",
                    (claim_id, excess),
                )
        node._pending_sources.clear()

        for claim_id in sorted(set(existing) - current):
            conn.execute("DELETE FROM claim_sources WHERE claim_id = ?", (claim_id,))
            conn.execute("DELETE FROM claims WHERE claim_id = ?", (claim_id,))

    def get_all_edge_tuples(self) -> List[Tuple[str, str, float]]:
        rows = self._conn.execute(
            "SELECT source_node_id, target_node_id, weight FROM knowledge_edges ORDER BY edge_id ASC"
        ).fetchall()
        return [(r["source_node_id"], r["target_node_id"], float(r["weight"])) for r in rows]

    @ResilienceGuard.retry_sync(max_tries=3)
    def upsert_node(self, node: KnowledgeNode, reindex: bool = True) -> None:
        with self._transaction():
            self._conn.execute(
                """
                INSERT INTO knowledge_nodes (
                    node_id, canonical_key, title, node_type,
                    sources_seen_json, sessions_seen_json,
                    verification_status, occurrence_count, decision_mentions,
                    retrieval_hits, helpful_votes, unhelpful_votes,
                    first_seen, last_seen, usefulness_json, usefulness_score, tier, is_evergreen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_key) DO UPDATE SET
                    title = excluded.title,
                    node_type = excluded.node_type,
                    sources_seen_json = excluded.sources_seen_json,
                    sessions_seen_json = excluded.sessions_seen_json,
                    verification_status = excluded.verification_status,
                    occurrence_count = excluded.occurrence_count,
                    decision_mentions = excluded.decision_mentions,
                    retrieval_hits = excluded.retrieval_hits,
                    helpful_votes = excluded.helpful_votes,
                    unhelpful_votes = excluded.unhelpful_votes,
                    last_seen = excluded.last_seen,
                    usefulness_json = excluded.usefulness_json,
                    usefulness_score = excluded.usefulness_score,
                    tier = excluded.tier,
                    is_evergreen = excluded.is_evergreen
                """,
                (
                    node.node_id,
                    node.canonical_key,
                    node.title,
                    node.node_type.value,
                    json.dumps(node.sources_seen, ensure_ascii=False),
                    json.dumps(node.sessions_seen, ensure_ascii=False),
                    node.verification_status.value,
                    node.occurrence_count,
                    node.decision_mentions,
                    node.retrieval_hits,
                    node.helpful_votes,
                    node.unhelpful_votes,
                    node.first_seen.isoformat(),
                    node.last_seen.isoformat(),
                    node.usefulness.model_dump_json(),
                    node.usefulness.composite_score,
                    node.usefulness.tier.value,
                    1 if node.is_evergreen else 0,
                ),
            )
            self._sync_claims(node)
            if reindex:  # False när det indexerade (titel, sammanfattning, fakta, taggar) är oförändrat
                self._write_node_fts(node)

    def update_scores(self, nodes: Sequence[KnowledgeNode]) -> None:
        """Skriv bara poäng och nivå för korten. Påståenden och sökindex berörs inte."""
        with self._transaction():
            self._conn.executemany(
                "UPDATE knowledge_nodes SET usefulness_json = ?, usefulness_score = ?, tier = ?, is_evergreen = ? WHERE node_id = ?",
                [
                    (
                        n.usefulness.model_dump_json(),
                        n.usefulness.composite_score,
                        n.usefulness.tier.value,
                        1 if n.is_evergreen else 0,
                        n.node_id,
                    )
                    for n in nodes
                ],
            )

    def bump_retrieval_hits(self, node_ids: Sequence[str]) -> None:
        if not node_ids:
            return
        with self._transaction():
            for nid in sorted(set(node_ids)):
                self._conn.execute(
                    "UPDATE knowledge_nodes SET retrieval_hits = retrieval_hits + 1 WHERE node_id = ?",
                    (nid,),
                )

    @ResilienceGuard.retry_sync(max_tries=3)
    def upsert_edge(self, edge: KnowledgeEdge) -> None:
        if not edge.evidence_event_ids:
            raise ValueError("En kant måste peka på minst en källhändelse (evidence_event_ids).")
        with self._transaction():
            existing = self._conn.execute(
                """
                SELECT edge_id FROM knowledge_edges
                WHERE source_node_id = ? AND target_node_id = ? AND relation = ?
                """,
                (edge.source_node_id, edge.target_node_id, edge.relation),
            ).fetchone()
            if existing:
                edge_id = existing["edge_id"]
                self._conn.execute(
                    "UPDATE knowledge_edges SET updated_at = ? WHERE edge_id = ?",
                    (edge.updated_at.isoformat(), edge_id),
                )
            else:
                edge_id = edge.edge_id
                self._conn.execute(
                    """
                    INSERT INTO knowledge_edges (
                        edge_id, source_node_id, target_node_id, relation, weight, updated_at
                    ) VALUES (?, ?, ?, ?, 0, ?)
                    """,
                    (
                        edge.edge_id,
                        edge.source_node_id,
                        edge.target_node_id,
                        edge.relation,
                        edge.updated_at.isoformat(),
                    ),
                )
            # Varje händelse bidrar en gång per kant. Kantens vikt är summan av källornas vikter,
            # och bara de senaste MAX_SOURCES_PER_EDGE källorna behålls.
            for event_id in edge.evidence_event_ids:
                self._conn.execute(
                    "INSERT OR IGNORE INTO edge_sources (edge_id, event_id, weight) VALUES (?, ?, ?)",
                    (edge_id, event_id, edge.weight),
                )
            excess = (
                self._conn.execute("SELECT COUNT(*) FROM edge_sources WHERE edge_id = ?", (edge_id,)).fetchone()[0]
                - MAX_SOURCES_PER_EDGE
            )
            if excess > 0:
                self._conn.execute(
                    "DELETE FROM edge_sources WHERE rowid IN "
                    "(SELECT rowid FROM edge_sources WHERE edge_id = ? ORDER BY rowid ASC LIMIT ?)",
                    (edge_id, excess),
                )
            self._conn.execute(
                "UPDATE knowledge_edges SET weight = (SELECT COALESCE(SUM(weight), 0) FROM edge_sources WHERE edge_id = ?) "
                "WHERE edge_id = ?",
                (edge_id, edge_id),
            )

    def get_node_degree(self, node_id: str, cap: Optional[int] = None) -> int:
        """Antal kanter vid kortet. Med ``cap`` räknas högst så många, vilket håller kostnaden fast för nav."""
        if cap is not None:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM (SELECT 1 FROM knowledge_edges "
                "WHERE source_node_id = ? OR target_node_id = ? LIMIT ?)",
                (node_id, node_id, cap),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM knowledge_edges WHERE source_node_id = ? OR target_node_id = ?",
                (node_id, node_id),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_neighbors(self, node_id: str, limit: int = 8) -> List[Tuple[str, KnowledgeNode, float]]:
        rows = self._conn.execute(
            """
            SELECT e.relation, e.weight, n.*
            FROM knowledge_edges e
            JOIN knowledge_nodes n
              ON (e.source_node_id = ? AND n.node_id = e.target_node_id)
              OR (e.target_node_id = ? AND n.node_id = e.source_node_id)
            ORDER BY e.weight DESC, n.usefulness_score DESC, n.canonical_key ASC
            LIMIT ?
            """,
            (node_id, node_id, limit),
        ).fetchall()
        return [(r["relation"], self._row_to_node(r), float(r["weight"])) for r in rows]

    def search_nodes(
        self,
        query: str,
        limit: int = 8,
        min_usefulness: float = 0.0,
        node_types: Optional[List[NodeType]] = None,
    ) -> List[KnowledgeNode]:
        tokens = extract_search_tokens(query)
        if tokens:
            fts_expr = " OR ".join(f'"{t}"*' for t in tokens)
            sql = """
                SELECT n.*
                FROM fts_nodes f
                JOIN knowledge_nodes n ON n.node_id = f.node_id
                WHERE fts_nodes MATCH ?
                  AND n.usefulness_score >= ?
            """
            params: List[Any] = [fts_expr, min_usefulness]
            if node_types:
                ph = ",".join("?" for _ in node_types)
                sql += f" AND n.node_type IN ({ph})"
                params.extend(nt.value for nt in node_types)
            sql += " ORDER BY (n.is_evergreen * 0.5 + n.usefulness_score * 2.5 - bm25(fts_nodes)) DESC, n.canonical_key ASC LIMIT ?"
            params.append(limit)
            try:
                rows = self._conn.execute(sql, params).fetchall()
                if rows:
                    return [self._row_to_node(r) for r in rows]
            except sqlite3.OperationalError:
                pass
        return self.get_top_nodes(limit=limit, min_usefulness=min_usefulness, node_types=node_types)

    def get_top_nodes(
        self,
        limit: int = 10,
        min_usefulness: float = 0.0,
        node_types: Optional[List[NodeType]] = None,
    ) -> List[KnowledgeNode]:
        sql = "SELECT * FROM knowledge_nodes WHERE usefulness_score >= ?"
        params: List[Any] = [min_usefulness]
        if node_types:
            ph = ",".join("?" for _ in node_types)
            sql += f" AND node_type IN ({ph})"
            params.extend(nt.value for nt in node_types)
        sql += " ORDER BY is_evergreen DESC, usefulness_score DESC, last_seen DESC, canonical_key ASC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_node(r) for r in rows]

    # -- Communication Debt --

    @ResilienceGuard.retry_sync(max_tries=3)
    def save_comm_debt(self, record: CommunicationDebtRecord) -> None:
        with self._transaction():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO communication_debt (
                    debt_id, created_at, workspace, source_actor, target_actor,
                    artifact_ref, artifact_estimated_lines, expected_read_coverage,
                    estimated_unread_lines, implicit_assumptions_json,
                    unanchored_references_json, missing_dod_json, debt_score,
                    verdict, risk_reasons_json, required_fixes_json, resolved, source_event_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.debt_id,
                    record.created_at.isoformat(),
                    record.workspace,
                    record.source_actor,
                    record.target_actor,
                    record.artifact_ref,
                    record.artifact_estimated_lines,
                    record.expected_read_coverage,
                    record.estimated_unread_lines,
                    json.dumps(record.implicit_assumptions, ensure_ascii=False),
                    json.dumps(record.unanchored_references, ensure_ascii=False),
                    json.dumps(record.missing_dod_dimensions, ensure_ascii=False),
                    record.debt_score,
                    record.verdict,
                    json.dumps(record.risk_reasons, ensure_ascii=False),
                    json.dumps(record.required_fixes, ensure_ascii=False),
                    1 if record.resolved else 0,
                    record.source_event_id,
                ),
            )

    def resolve_comm_debt(self, debt_ids: Sequence[str]) -> int:
        if not debt_ids:
            return 0
        ph = ",".join("?" for _ in debt_ids)
        with self._transaction():
            cur = self._conn.execute(
                f"UPDATE communication_debt SET resolved = 1 WHERE debt_id IN ({ph})",
                list(debt_ids),
            )
            return cur.rowcount

    def get_open_comm_debt(self, workspace: Optional[str] = None, limit: int = 10) -> List[CommunicationDebtRecord]:
        if workspace:
            rows = self._conn.execute(
                """
                SELECT * FROM communication_debt
                WHERE resolved = 0 AND (workspace = ? OR workspace = 'global')
                ORDER BY debt_score DESC, created_at DESC LIMIT ?
                """,
                (workspace, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM communication_debt WHERE resolved = 0 ORDER BY debt_score DESC, created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_debt(r) for r in rows]

    # -- Rensning i kaskad och livslängd (M2 i docs/FORSLAG.md) --

    @staticmethod
    def _chunks(items: Sequence[str], size: int = 400):
        for start in range(0, len(items), size):
            yield list(items[start : start + size])

    def _delete_steps(self, step_ids: Sequence[str], report: Dict[str, int]) -> List[str]:
        """Ta bort steg med sina händelsekopplingar. Returnerar berörda episoder."""
        episode_ids: List[str] = []
        for chunk in self._chunks(list(step_ids)):
            ph = ",".join("?" for _ in chunk)
            episode_ids += [
                r[0]
                for r in self._conn.execute(f"SELECT DISTINCT episode_id FROM episode_steps WHERE step_id IN ({ph})", chunk)
            ]
            self._conn.execute(f"DELETE FROM step_events WHERE step_id IN ({ph})", chunk)
            report["steps"] += self._conn.execute(f"DELETE FROM episode_steps WHERE step_id IN ({ph})", chunk).rowcount
        return sorted(set(episode_ids))

    def _delete_episode_rows(self, episode_id: str) -> None:
        self._conn.execute(
            "DELETE FROM step_events WHERE step_id IN (SELECT step_id FROM episode_steps WHERE episode_id = ?)", (episode_id,)
        )
        self._conn.execute("DELETE FROM episode_steps WHERE episode_id = ?", (episode_id,))
        self._conn.execute("DELETE FROM fts_episodes WHERE rowid = ?", (self._fts_rowid(episode_id),))
        self._conn.execute("DELETE FROM episodes WHERE episode_id = ?", (episode_id,))

    def _refresh_episodes(self, episode_ids: Sequence[str], report: Dict[str, int]) -> None:
        """Räkna om titel, appar, entiteter och text ur de steg som finns kvar. Tom episod tas bort."""
        for episode_id in episode_ids:
            row = self._conn.execute("SELECT * FROM episodes WHERE episode_id = ?", (episode_id,)).fetchone()
            if row is None:
                continue
            episode = self._row_to_episode(row)
            if not episode.steps:
                self._delete_episode_rows(episode_id)
                report["episodes"] += 1
                continue
            episode.apps_involved = list(dict.fromkeys(s.app_name for s in episode.steps))
            if any(s.entities is None for s in episode.steps):
                episode.entities = []  # okänt ursprung (v1-steg): hellre inga entiteter än rensade
            else:
                episode.entities = list(dict.fromkeys(e for s in episode.steps for e in (s.entities or [])))
            episode.title = (
                " → ".join(episode.entities[:3]) if episode.entities else f"Arbetsflöde i {episode.apps_involved[0]}"
            )
            episode.started_at = episode.steps[0].timestamp
            episode.updated_at = episode.steps[-1].timestamp
            episode.compact_summary = episode.render_compact()
            episode.token_estimate = estimate_tokens(episode.compact_summary)
            self.upsert_episode(episode)

    def _delete_node_rows(self, node_id: str, report: Dict[str, int]) -> None:
        edge_ids = [
            r[0]
            for r in self._conn.execute(
                "SELECT edge_id FROM knowledge_edges WHERE source_node_id = ? OR target_node_id = ?", (node_id, node_id)
            )
        ]
        for chunk in self._chunks(edge_ids):
            ph = ",".join("?" for _ in chunk)
            self._conn.execute(f"DELETE FROM edge_sources WHERE edge_id IN ({ph})", chunk)
            report["edges"] += self._conn.execute(f"DELETE FROM knowledge_edges WHERE edge_id IN ({ph})", chunk).rowcount
        self._conn.execute(
            "DELETE FROM claim_sources WHERE claim_id IN (SELECT claim_id FROM claims WHERE node_id = ?)", (node_id,)
        )
        report["claims"] += self._conn.execute("DELETE FROM claims WHERE node_id = ?", (node_id,)).rowcount
        self._conn.execute("DELETE FROM fts_nodes WHERE rowid = ?", (self._fts_rowid(node_id),))
        self._conn.execute("DELETE FROM knowledge_nodes WHERE node_id = ?", (node_id,))
        report["nodes"] += 1

    def _refresh_nodes(self, node_hits: Dict[str, Tuple[int, int]], report: Dict[str, int]) -> None:
        """
        Uppdatera kort som förlorat påståenden. ``node_hits`` anger per kort hur många rensade
        händelser (och hur många handlingar bland dem) som var källor. Kort utan påståenden tas bort.
        """
        for node_id, (purged_events, purged_actions) in sorted(node_hits.items()):
            row = self._conn.execute("SELECT * FROM knowledge_nodes WHERE node_id = ?", (node_id,)).fetchone()
            if row is None:
                continue
            node = self._row_to_node(row)
            if not node.claims:
                self._delete_node_rows(node_id, report)
                continue
            remaining = self._conn.execute(
                """
                SELECT e.app_name, e.session_id FROM events e
                WHERE e.event_id IN (
                    SELECT cs.event_id FROM claim_sources cs JOIN claims c ON c.claim_id = cs.claim_id WHERE c.node_id = ?
                )
                ORDER BY e.timestamp ASC, e.event_id ASC
                """,
                (node_id,),
            ).fetchall()
            if remaining:
                node.sources_seen = list(dict.fromkeys(r["app_name"] for r in remaining))
                node.sessions_seen = list(dict.fromkeys(r["session_id"] for r in remaining))
            node.occurrence_count = max(1, node.occurrence_count - purged_events)
            node.decision_mentions = max(0, node.decision_mentions - purged_actions)
            self.upsert_node(node)

    @_transactional
    def purge_events(self, event_ids: Sequence[str]) -> Dict[str, int]:
        """
        Radera händelser och allt som bara vilade på dem: steg, episoder, påståenden, kort, kanter
        och skulder. Ett steg försvinner om någon av dess händelser rensas; ett påstående, ett kort
        eller en kant försvinner när sista källan gör det.

        Allt sker i en transaktion. En avbruten rensning lämnar lagret som det var, och kan köras om.
        """
        report = {"events": 0, "steps": 0, "episodes": 0, "claims": 0, "nodes": 0, "edges": 0, "debts": 0}
        ids = list(dict.fromkeys(event_ids))
        self.last_purged_event_ids = ids
        if not ids:
            return report
        conn = self._conn
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _purge (event_id TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM _purge")
        conn.executemany("INSERT OR IGNORE INTO _purge (event_id) VALUES (?)", [(i,) for i in ids])
        in_purge = "(SELECT event_id FROM _purge)"

        # 1. Episodsteg
        step_ids = [r[0] for r in conn.execute(f"SELECT DISTINCT step_id FROM step_events WHERE event_id IN {in_purge}")]
        self._refresh_episodes(self._delete_steps(step_ids, report), report)

        # 2. Påståenden och kort
        node_hits = {
            r["node_id"]: (int(r["n"]), int(r["actions"]))
            for r in conn.execute(
                f"""
                SELECT c.node_id,
                       COUNT(DISTINCT cs.event_id) AS n,
                       COUNT(DISTINCT CASE WHEN c.kind IN ('status', 'decision', 'outcome') THEN cs.event_id END) AS actions
                FROM claim_sources cs JOIN claims c ON c.claim_id = cs.claim_id
                WHERE cs.event_id IN {in_purge}
                GROUP BY c.node_id
                """
            ).fetchall()
        }
        conn.execute(f"DELETE FROM claim_sources WHERE event_id IN {in_purge}")
        report["claims"] += conn.execute(
            "DELETE FROM claims WHERE claim_id NOT IN (SELECT claim_id FROM claim_sources)"
        ).rowcount
        self._refresh_nodes(node_hits, report)

        # 3. Kanter
        edge_ids = [r[0] for r in conn.execute(f"SELECT DISTINCT edge_id FROM edge_sources WHERE event_id IN {in_purge}")]
        conn.execute(f"DELETE FROM edge_sources WHERE event_id IN {in_purge}")
        report["edges"] += conn.execute(
            "DELETE FROM knowledge_edges WHERE edge_id NOT IN (SELECT edge_id FROM edge_sources)"
        ).rowcount
        for chunk in self._chunks(edge_ids):
            ph = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE knowledge_edges SET weight = (SELECT COALESCE(SUM(s.weight), 0) FROM edge_sources s "
                f"WHERE s.edge_id = knowledge_edges.edge_id) WHERE edge_id IN ({ph})",
                chunk,
            )

        # 4. Skulder som härleddes ur händelserna
        report["debts"] += conn.execute(f"DELETE FROM communication_debt WHERE source_event_id IN {in_purge}").rowcount

        # 5. Händelserna sist
        report["events"] += conn.execute(f"DELETE FROM events WHERE event_id IN {in_purge}").rowcount
        return report

    # Kolumner med fångad text, per tabell. Fritextrensningen söker i samtliga.
    # Varje textkolumn i schemat ska stå här eller i PURGE_TEXT_EXEMPT; testet
    # test_every_text_column_is_covered_or_exempt faller annars. En ny kolumn kan därför aldrig
    # hamna utanför rensningen av misstag.
    PURGE_TEXT_COLUMNS: Dict[str, Tuple[str, ...]] = {
        "events": (
            "content", "window_title", "url", "workspace", "profile_name", "tags_json", "metadata_json",
            "app_name", "actor", "session_id",
        ),
        "episode_steps": ("detail", "heading", "url", "entities_json", "app_name", "primary_key"),
        "episodes": ("title", "entities_json", "apps_json", "compact_summary", "session_id"),
        "claims": ("text",),
        "knowledge_nodes": ("title", "canonical_key", "sources_seen_json", "sessions_seen_json"),
        "communication_debt": (
            "workspace", "source_actor", "target_actor", "artifact_ref", "implicit_assumptions_json",
            "unanchored_references_json", "missing_dod_json", "risk_reasons_json", "required_fixes_json",
        ),
    }
    # Kolumner utan fångad text: id:n, tidsstämplar, fasta vokabulärer och tal. Policyn undantas
    # med avsikt: den innehåller dina egna regler, och en regel som nämner texten ska stå kvar.
    PURGE_TEXT_EXEMPT: Dict[str, Tuple[str, ...]] = {
        "events": ("event_id", "timestamp", "source_type", "kind", "language"),
        "episode_steps": ("step_id", "episode_id", "timestamp"),
        "episodes": ("episode_id", "started_at", "updated_at"),
        "claims": ("claim_id", "node_id", "kind", "status", "created_at"),
        "knowledge_nodes": (
            "node_id", "node_type", "verification_status", "first_seen", "last_seen", "usefulness_json", "tier",
        ),
        "communication_debt": ("debt_id", "created_at", "verdict", "source_event_id"),
        "knowledge_edges": ("edge_id", "source_node_id", "target_node_id", "relation", "updated_at"),
        "claim_sources": ("claim_id", "event_id"),
        "edge_sources": ("edge_id", "event_id"),
        "step_events": ("step_id", "event_id"),
        "capture_policy_state": ("policy_key", "policy_json", "updated_at"),
        "collector_state": ("collector", "state_key", "state_value", "updated_at"),
    }

    _SESSION_COLUMNS = {"events": "session_id", "episodes": "session_id", "knowledge_nodes": "sessions_seen_json"}
    _NODE_IDENTITY_COLUMNS = ("title", "canonical_key")

    def _rows_containing(
        self, table: str, key: str, patterns: Sequence[str], only: Optional[Sequence[str]] = None
    ) -> List[str]:
        """
        Nyckeln för varje rad i ``table`` där någon textkolumn matchar något av mönstren.

        Kolumner med sessions-id:n prövas för sig: ett id som motorn själv skapat är ingen fångad
        text och ger aldrig träff. Annars skulle en sökning på "ses" radera allt.
        """
        wanted = list(only) if only is not None else list(self.PURGE_TEXT_COLUMNS[table])
        session_col = self._SESSION_COLUMNS.get(table)
        if session_col not in wanted:
            session_col = None
        columns = [c for c in wanted if c != session_col]
        found: List[str] = []
        if columns:
            clause = " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in columns for _ in patterns)
            params = [pattern for _ in columns for pattern in patterns]
            found += [r[0] for r in self._conn.execute(f"SELECT {key} FROM {table} WHERE {clause}", params).fetchall()]
        if session_col:
            clause = " OR ".join(f"{session_col} LIKE ? ESCAPE '\\'" for _ in patterns)
            rows = self._conn.execute(f"SELECT {key}, {session_col} FROM {table} WHERE {clause}", list(patterns)).fetchall()
            for row in rows:
                value = row[1] or ""
                names = json.loads(value) if session_col.endswith("_json") else [value]
                if any(
                    needle in str(name).lower()
                    for name in names
                    if not GENERATED_SESSION_RE.match(str(name))
                    for needle in self._purge_needles
                ):
                    found.append(row[0])
        return [f for f in dict.fromkeys(found) if f]

    def _select_in(self, sql: str, ids: Sequence[str]) -> List[str]:
        """Kör ``sql`` (med ``{ph}`` för id-listan) i omgångar och samla första kolumnen."""
        out: List[str] = []
        for chunk in self._chunks(list(ids)):
            ph = ",".join("?" for _ in chunk)
            out += [r[0] for r in self._conn.execute(sql.format(ph=ph), chunk).fetchall() if r[0]]
        return out

    @_transactional
    def purge_text(self, needle: str) -> Dict[str, int]:
        """
        Radera allt som innehåller ``needle`` (minst tre tecken; a–z jämförs utan skiftläge), i varje
        lager och varje textkolumn (``PURGE_TEXT_COLUMNS``). Händelser som bär texten rensas i kaskad.
        Det som inte hänger på en lagrad händelse tas bort direkt: äldre material utan källa, och
        skulder som skapats genom granskning av en fil.

        Texten söks också så som den står inuti en JSON-kolumn (t.ex. en Windows-sökväg, där varje
        bakstreck är dubblerat).
        """
        text = needle.strip()
        if len(text) < 3:
            raise ValueError("Fritextrensning kräver minst tre tecken.")
        conn = self._conn

        def like(value: str) -> str:
            return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

        patterns = [like(text)]
        as_json = json.dumps(text, ensure_ascii=False)[1:-1]
        if as_json != text:
            patterns.append(like(as_json))
        self._purge_needles = [text.lower()]

        def steps_to_remove() -> List[str]:
            # Bara stegen som själva bär texten. Episodens titel, entiteter och sammanfattning härleds ur
            # stegen och räknas om när de tas bort; en träff där får aldrig dra med sig resten av episoden.
            return self._rows_containing("episode_steps", "step_id", patterns)

        # 1. Samla händelserna som bär texten, direkt eller genom det som härletts ur dem.
        event_ids = set(self._rows_containing("events", "event_id", patterns))
        event_ids |= set(self._select_in("SELECT event_id FROM step_events WHERE step_id IN ({ph})", steps_to_remove()))
        claim_ids = self._rows_containing("claims", "claim_id", patterns)
        claim_ids += self._select_in(
            "SELECT claim_id FROM claims WHERE node_id IN ({ph})",
            # Bara kortets namn och nyckel. Listorna över appar och sessioner härleds ur händelserna och
            # räknas om; en träff där får aldrig dra med sig kortets övriga händelser.
            self._rows_containing("knowledge_nodes", "node_id", patterns, only=self._NODE_IDENTITY_COLUMNS),
        )
        event_ids |= set(self._select_in("SELECT event_id FROM claim_sources WHERE claim_id IN ({ph})", claim_ids))
        report = self.purge_events(sorted(i for i in event_ids if not i.startswith("legacy:")))

        # 2. Det som fortfarande matchar hängde inte på någon lagrad händelse och tas bort direkt.
        for node_id in self._rows_containing("knowledge_nodes", "node_id", patterns, only=self._NODE_IDENTITY_COLUMNS):
            self._delete_node_rows(node_id, report)
        # Kort där texten bara står kvar i listan över appar eller sessioner: posten stryks, kortet står kvar.
        for node_id in self._rows_containing("knowledge_nodes", "node_id", patterns):
            row = conn.execute(
                "SELECT sources_seen_json, sessions_seen_json FROM knowledge_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
            kept = [
                json.dumps(
                    [item for item in json.loads(row[col] or "[]") if not any(n in str(item).lower() for n in self._purge_needles)],
                    ensure_ascii=False,
                )
                for col in ("sources_seen_json", "sessions_seen_json")
            ]
            conn.execute(
                "UPDATE knowledge_nodes SET sources_seen_json = ?, sessions_seen_json = ? WHERE node_id = ?", (*kept, node_id)
            )
        leftover_claims = self._rows_containing("claims", "claim_id", patterns)
        touched_nodes = self._select_in("SELECT node_id FROM claims WHERE claim_id IN ({ph})", leftover_claims)
        for chunk in self._chunks(leftover_claims):
            ph = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM claim_sources WHERE claim_id IN ({ph})", chunk)
            report["claims"] += conn.execute(f"DELETE FROM claims WHERE claim_id IN ({ph})", chunk).rowcount
        self._refresh_nodes({node_id: (0, 0) for node_id in touched_nodes}, report)
        self._refresh_episodes(self._delete_steps(steps_to_remove(), report), report)
        for episode_id in self._rows_containing("episodes", "episode_id", patterns):
            self._delete_episode_rows(episode_id)
            report["episodes"] += 1
        for chunk in self._chunks(self._rows_containing("communication_debt", "debt_id", patterns)):
            ph = ",".join("?" for _ in chunk)
            report["debts"] += conn.execute(f"DELETE FROM communication_debt WHERE debt_id IN ({ph})", chunk).rowcount
        return report

    @_transactional
    def delete_node(self, canonical_key: str) -> Dict[str, int]:
        """Ta bort ett kort med påståenden och kanter. Händelser och episoder ligger kvar till sin gräns."""
        report = {"events": 0, "steps": 0, "episodes": 0, "claims": 0, "nodes": 0, "edges": 0, "debts": 0}
        row = self._conn.execute("SELECT node_id FROM knowledge_nodes WHERE canonical_key = ?", (canonical_key,)).fetchone()
        if row is not None:
            self._delete_node_rows(row["node_id"], report)
        return report

    @_transactional
    def apply_retention(
        self,
        now: datetime,
        event_days: int,
        episode_days: int,
        debt_days: int,
    ) -> Dict[str, int]:
        """
        Livslängd per lager:
          - Brusepisoder (utan entiteter) äldre än ``event_days``: händelserna rensas i kaskad.
          - Övriga episoder äldre än ``episode_days`` tas bort.
          - Händelser äldre än ``event_days``: raderas om inget pekar på dem, annars töms innehållet.
            Fälten som regler matchar på ligger kvar så att retroaktiv rensning fungerar.
          - Lösta skulder äldre än ``debt_days`` tas bort.
        """
        conn = self._conn
        event_cutoff = (now - timedelta(days=event_days)).isoformat()
        episode_cutoff = (now - timedelta(days=episode_days)).isoformat()
        debt_cutoff = (now - timedelta(days=debt_days)).isoformat()
        report = {"noise_events": 0, "noise_episodes": 0, "episodes": 0, "events_deleted": 0, "events_emptied": 0, "debts": 0}

        noise_events = [
            r[0]
            for r in conn.execute(
                """
                SELECT se.event_id FROM step_events se
                JOIN episode_steps s ON s.step_id = se.step_id
                JOIN episodes ep ON ep.episode_id = s.episode_id
                WHERE ep.entities_json = '[]' AND ep.updated_at < ?
                  AND se.event_id NOT IN (
                      SELECT source_event_id FROM communication_debt WHERE source_event_id IS NOT NULL AND resolved = 0
                  )
                """,
                (event_cutoff,),
            ).fetchall()
        ]
        purged = self.purge_events(noise_events)
        report["noise_events"], report["noise_episodes"] = purged["events"], purged["episodes"]

        for row in conn.execute("SELECT episode_id FROM episodes WHERE updated_at < ?", (episode_cutoff,)).fetchall():
            self._delete_episode_rows(row["episode_id"])
            report["episodes"] += 1

        referenced = (
            "(SELECT event_id FROM step_events UNION SELECT event_id FROM claim_sources "
            "UNION SELECT event_id FROM edge_sources "
            "UNION SELECT source_event_id FROM communication_debt WHERE source_event_id IS NOT NULL)"
        )
        report["events_deleted"] = conn.execute(
            f"DELETE FROM events WHERE timestamp < ? AND event_id NOT IN {referenced}", (event_cutoff,)
        ).rowcount
        report["events_emptied"] = conn.execute(
            "UPDATE events SET content = '', tags_json = '[]', metadata_json = '{}', compacted = 1 "
            "WHERE timestamp < ? AND (" + self._HAS_PAYLOAD + " OR compacted = 0)",
            (event_cutoff,),
        ).rowcount
        report["debts"] = conn.execute(
            "DELETE FROM communication_debt WHERE resolved = 1 AND created_at < ?", (debt_cutoff,)
        ).rowcount
        return report

    def compact_storage(self) -> None:
        """Städa FTS-indexen och trunkera WAL så att raderat innehåll inte finns kvar i någon fil."""
        for table in ("fts_nodes", "fts_episodes"):
            self._conn.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
        self._conn.commit()
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # -- Stats & Mappers --

    def get_stats(self) -> Dict[str, Any]:
        counts: Dict[str, Any] = {}
        for tbl in ("events", "episodes", "knowledge_nodes", "knowledge_edges", "communication_debt"):
            row = self._conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
            counts[tbl] = int(row["c"]) if row else 0
        avg_row = self._conn.execute("SELECT AVG(usefulness_score) AS avg_u FROM knowledge_nodes").fetchone()
        eg_row = self._conn.execute("SELECT COUNT(*) AS eg FROM knowledge_nodes WHERE is_evergreen = 1").fetchone()
        od_row = self._conn.execute("SELECT COUNT(*) AS od FROM communication_debt WHERE resolved = 0").fetchone()
        tier_rows = self._conn.execute("SELECT tier, COUNT(*) AS c FROM knowledge_nodes GROUP BY tier").fetchall()
        counts["avg_node_usefulness"] = round(float(avg_row["avg_u"] or 0.0), 4)
        counts["evergreen_nodes"] = int(eg_row["eg"] or 0)
        counts["open_comm_debt"] = int(od_row["od"] or 0)
        counts["tiers"] = {r["tier"]: int(r["c"]) for r in tier_rows}
        counts["claims"] = int(self._conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0])
        counts["schema_version"] = self.schema_version()
        return counts

    @staticmethod
    def _row_to_event(r: sqlite3.Row) -> RawContextEvent:
        return RawContextEvent(
            event_id=r["event_id"],
            timestamp=datetime.fromisoformat(r["timestamp"]),
            session_id=r["session_id"],
            source_type=ContextSourceType(r["source_type"]),
            kind=EventKind(r["kind"]),
            app_name=r["app_name"],
            profile_name=r["profile_name"],
            window_title=r["window_title"] or "",
            is_incognito=bool(r["is_incognito"]),
            url=r["url"],
            workspace=r["workspace"],
            content=r["content"] or "",
            actor=r["actor"] or "user",
            language=r["language"],
            tags=json.loads(r["tags_json"] or "[]"),
            metadata=json.loads(r["metadata_json"] or "{}"),
        )

    def _load_steps(self, episode_id: str) -> List[EpisodeStep]:
        found: Dict[str, List[Tuple[int, str]]] = {}
        for row in self._conn.execute(
            "SELECT se.step_id, se.event_id, se.rowid AS rid FROM episode_steps s CROSS JOIN step_events se "
            "ON se.step_id = s.step_id WHERE s.episode_id = ?",
            (episode_id,),
        ):
            found.setdefault(row["step_id"], []).append((row["rid"], row["event_id"]))
        events: Dict[str, List[str]] = {sid: [e for _, e in sorted(items)] for sid, items in found.items()}
        return [
            EpisodeStep(
                step_id=row["step_id"],
                timestamp=datetime.fromisoformat(row["timestamp"]),
                heading=row["heading"],
                detail=row["detail"],
                app_name=row["app_name"],
                url=row["url"],
                event_ids=events.get(row["step_id"], []),
                entities=None if row["entities_json"] is None else json.loads(row["entities_json"]),
                primary_key=row["primary_key"],
            )
            for row in self._conn.execute(
                "SELECT * FROM episode_steps WHERE episode_id = ? ORDER BY position ASC", (episode_id,)
            ).fetchall()
        ]

    def _row_to_episode(self, r: sqlite3.Row) -> Episode:
        return Episode(
            episode_id=r["episode_id"],
            session_id=r["session_id"],
            started_at=datetime.fromisoformat(r["started_at"]),
            updated_at=datetime.fromisoformat(r["updated_at"]),
            title=r["title"],
            apps_involved=json.loads(r["apps_json"]),
            entities=json.loads(r["entities_json"]),
            steps=self._load_steps(r["episode_id"]),
            compact_summary=r["compact_summary"],
            token_estimate=int(r["token_estimate"]),
        )

    def _row_to_node(self, r: sqlite3.Row, claims: Optional[List[Claim]] = None) -> KnowledgeNode:
        if claims is None:
            claims = self._load_claims([r["node_id"]])[r["node_id"]]
        return KnowledgeNode(
            node_id=r["node_id"],
            canonical_key=r["canonical_key"],
            title=r["title"],
            node_type=NodeType(r["node_type"]),
            claims=claims,
            sources_seen=json.loads(r["sources_seen_json"]),
            sessions_seen=json.loads(r["sessions_seen_json"]),
            verification_status=VerificationStatus(r["verification_status"]),
            occurrence_count=int(r["occurrence_count"]),
            decision_mentions=int(r["decision_mentions"]),
            retrieval_hits=int(r["retrieval_hits"]),
            helpful_votes=int(r["helpful_votes"]),
            unhelpful_votes=int(r["unhelpful_votes"]),
            first_seen=datetime.fromisoformat(r["first_seen"]),
            last_seen=datetime.fromisoformat(r["last_seen"]),
            usefulness=UsefulnessBreakdown.model_validate_json(r["usefulness_json"]),
            is_evergreen=bool(r["is_evergreen"]),
        )

    @staticmethod
    def _row_to_debt(r: sqlite3.Row) -> CommunicationDebtRecord:
        return CommunicationDebtRecord(
            debt_id=r["debt_id"],
            created_at=datetime.fromisoformat(r["created_at"]),
            workspace=r["workspace"],
            source_actor=r["source_actor"],
            target_actor=r["target_actor"],
            artifact_ref=r["artifact_ref"],
            artifact_estimated_lines=int(r["artifact_estimated_lines"]),
            expected_read_coverage=float(r["expected_read_coverage"]),
            estimated_unread_lines=int(r["estimated_unread_lines"]),
            implicit_assumptions=json.loads(r["implicit_assumptions_json"]),
            unanchored_references=json.loads(r["unanchored_references_json"]),
            missing_dod_dimensions=json.loads(r["missing_dod_json"]),
            debt_score=float(r["debt_score"]),
            verdict=r["verdict"],
            risk_reasons=json.loads(r["risk_reasons_json"]),
            required_fixes=json.loads(r["required_fixes_json"]),
            resolved=bool(r["resolved"]),
            source_event_id=r["source_event_id"],
        )
