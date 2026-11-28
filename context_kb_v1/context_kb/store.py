# -*- coding: utf-8 -*-
"""
Lokal SQLite + WAL + FTS5 kontextdatabas och kunskapsgraf.

All sökning har deterministisk ordning (tie-breakers på canonical_key/timestamp) så att
samma databas + samma fråga alltid ger exakt samma resultat.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .models import (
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
        steps_json TEXT NOT NULL,
        compact_summary TEXT NOT NULL,
        token_estimate INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_episodes_updated ON episodes(updated_at DESC);

    CREATE TABLE IF NOT EXISTS knowledge_nodes (
        node_id TEXT PRIMARY KEY,
        canonical_key TEXT UNIQUE NOT NULL,
        title TEXT NOT NULL,
        node_type TEXT NOT NULL,
        summary TEXT,
        facts_json TEXT NOT NULL,
        open_questions_json TEXT NOT NULL,
        related_urls_json TEXT NOT NULL,
        sources_seen_json TEXT NOT NULL,
        sessions_seen_json TEXT NOT NULL,
        tags_json TEXT NOT NULL,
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
        evidence_json TEXT NOT NULL,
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
        resolved INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_debt_open ON communication_debt(resolved, debt_score DESC);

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
    """

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    @ResilienceGuard.retry_sync(max_tries=3)
    def _init_schema(self) -> None:
        self._conn.executescript(self.SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- Policy --

    def save_policy(self, policy: CapturePolicy) -> None:
        with self._conn:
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
        with self._conn:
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

    def delete_events(self, event_ids: Sequence[str]) -> int:
        if not event_ids:
            return 0
        placeholders = ",".join("?" for _ in event_ids)
        with self._conn:
            cur = self._conn.execute(f"DELETE FROM events WHERE event_id IN ({placeholders})", list(event_ids))
            return cur.rowcount

    def mark_event_compacted(self, event_id: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE events SET compacted = 1 WHERE event_id = ?", (event_id,))

    def compact_old_events(self, retention_days: int, reference_time: Optional[datetime] = None) -> int:
        cutoff = ((reference_time or utc_now()) - timedelta(days=retention_days)).isoformat()
        with self._conn:
            cur = self._conn.execute("DELETE FROM events WHERE timestamp < ? AND compacted = 1", (cutoff,))
            return cur.rowcount

    # -- Episodes --

    @ResilienceGuard.retry_sync(max_tries=3)
    def upsert_episode(self, episode: Episode) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO episodes (
                    episode_id, session_id, started_at, updated_at, title,
                    apps_json, entities_json, steps_json, compact_summary, token_estimate
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    title = excluded.title,
                    apps_json = excluded.apps_json,
                    entities_json = excluded.entities_json,
                    steps_json = excluded.steps_json,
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
                    json.dumps([s.model_dump(mode="json") for s in episode.steps], ensure_ascii=False),
                    episode.compact_summary,
                    episode.token_estimate,
                ),
            )
            self._conn.execute("DELETE FROM fts_episodes WHERE episode_id = ?", (episode.episode_id,))
            self._conn.execute(
                "INSERT INTO fts_episodes (episode_id, title, entities, compact_summary) VALUES (?, ?, ?, ?)",
                (episode.episode_id, episode.title, " ".join(episode.entities), episode.compact_summary),
            )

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

    def get_node_by_key(self, canonical_key: str) -> Optional[KnowledgeNode]:
        row = self._conn.execute(
            "SELECT * FROM knowledge_nodes WHERE canonical_key = ?", (canonical_key,)
        ).fetchone()
        return self._row_to_node(row) if row else None

    def get_all_nodes(self) -> List[KnowledgeNode]:
        rows = self._conn.execute("SELECT * FROM knowledge_nodes ORDER BY canonical_key ASC").fetchall()
        return [self._row_to_node(r) for r in rows]

    def get_all_edge_tuples(self) -> List[Tuple[str, str, float]]:
        rows = self._conn.execute(
            "SELECT source_node_id, target_node_id, weight FROM knowledge_edges ORDER BY edge_id ASC"
        ).fetchall()
        return [(r["source_node_id"], r["target_node_id"], float(r["weight"])) for r in rows]

    @ResilienceGuard.retry_sync(max_tries=3)
    def upsert_node(self, node: KnowledgeNode) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO knowledge_nodes (
                    node_id, canonical_key, title, node_type, summary,
                    facts_json, open_questions_json, related_urls_json,
                    sources_seen_json, sessions_seen_json, tags_json,
                    verification_status, occurrence_count, decision_mentions,
                    retrieval_hits, helpful_votes, unhelpful_votes,
                    first_seen, last_seen, usefulness_json, usefulness_score, tier, is_evergreen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_key) DO UPDATE SET
                    title = excluded.title,
                    node_type = excluded.node_type,
                    summary = excluded.summary,
                    facts_json = excluded.facts_json,
                    open_questions_json = excluded.open_questions_json,
                    related_urls_json = excluded.related_urls_json,
                    sources_seen_json = excluded.sources_seen_json,
                    sessions_seen_json = excluded.sessions_seen_json,
                    tags_json = excluded.tags_json,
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
                    node.summary,
                    json.dumps(node.facts, ensure_ascii=False),
                    json.dumps(node.open_questions, ensure_ascii=False),
                    json.dumps(node.related_urls, ensure_ascii=False),
                    json.dumps(node.sources_seen, ensure_ascii=False),
                    json.dumps(node.sessions_seen, ensure_ascii=False),
                    json.dumps(node.tags, ensure_ascii=False),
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
            self._conn.execute("DELETE FROM fts_nodes WHERE node_id = ?", (node.node_id,))
            self._conn.execute(
                "INSERT INTO fts_nodes (node_id, title, canonical_key, summary, facts, tags) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    node.node_id,
                    node.title,
                    node.canonical_key,
                    node.summary,
                    " ".join(node.facts),
                    " ".join(node.tags),
                ),
            )

    def bump_retrieval_hits(self, node_ids: Sequence[str]) -> None:
        if not node_ids:
            return
        with self._conn:
            for nid in sorted(set(node_ids)):
                self._conn.execute(
                    "UPDATE knowledge_nodes SET retrieval_hits = retrieval_hits + 1 WHERE node_id = ?",
                    (nid,),
                )

    @ResilienceGuard.retry_sync(max_tries=3)
    def upsert_edge(self, edge: KnowledgeEdge) -> None:
        with self._conn:
            existing = self._conn.execute(
                """
                SELECT edge_id, weight, evidence_json FROM knowledge_edges
                WHERE source_node_id = ? AND target_node_id = ? AND relation = ?
                """,
                (edge.source_node_id, edge.target_node_id, edge.relation),
            ).fetchone()
            if existing:
                old_ev = json.loads(existing["evidence_json"])
                merged = list(dict.fromkeys(old_ev + edge.evidence_event_ids))[-20:]
                self._conn.execute(
                    "UPDATE knowledge_edges SET weight = ?, evidence_json = ?, updated_at = ? WHERE edge_id = ?",
                    (existing["weight"] + edge.weight, json.dumps(merged), edge.updated_at.isoformat(), existing["edge_id"]),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO knowledge_edges (
                        edge_id, source_node_id, target_node_id, relation, weight, evidence_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edge.edge_id,
                        edge.source_node_id,
                        edge.target_node_id,
                        edge.relation,
                        edge.weight,
                        json.dumps(edge.evidence_event_ids, ensure_ascii=False),
                        edge.updated_at.isoformat(),
                    ),
                )

    def get_node_degree(self, node_id: str) -> int:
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
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO communication_debt (
                    debt_id, created_at, workspace, source_actor, target_actor,
                    artifact_ref, artifact_estimated_lines, expected_read_coverage,
                    estimated_unread_lines, implicit_assumptions_json,
                    unanchored_references_json, missing_dod_json, debt_score,
                    verdict, risk_reasons_json, required_fixes_json, resolved
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )

    def resolve_comm_debt(self, debt_ids: Sequence[str]) -> int:
        if not debt_ids:
            return 0
        ph = ",".join("?" for _ in debt_ids)
        with self._conn:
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

    @staticmethod
    def _row_to_episode(r: sqlite3.Row) -> Episode:
        return Episode(
            episode_id=r["episode_id"],
            session_id=r["session_id"],
            started_at=datetime.fromisoformat(r["started_at"]),
            updated_at=datetime.fromisoformat(r["updated_at"]),
            title=r["title"],
            apps_involved=json.loads(r["apps_json"]),
            entities=json.loads(r["entities_json"]),
            steps=[EpisodeStep.model_validate(s) for s in json.loads(r["steps_json"])],
            compact_summary=r["compact_summary"],
            token_estimate=int(r["token_estimate"]),
        )

    @staticmethod
    def _row_to_node(r: sqlite3.Row) -> KnowledgeNode:
        return KnowledgeNode(
            node_id=r["node_id"],
            canonical_key=r["canonical_key"],
            title=r["title"],
            node_type=NodeType(r["node_type"]),
            summary=r["summary"] or "",
            facts=json.loads(r["facts_json"]),
            open_questions=json.loads(r["open_questions_json"]),
            related_urls=json.loads(r["related_urls_json"]),
            sources_seen=json.loads(r["sources_seen_json"]),
            sessions_seen=json.loads(r["sessions_seen_json"]),
            tags=json.loads(r["tags_json"]),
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
        )
