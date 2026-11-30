# -*- coding: utf-8 -*-
"""
Schemamigreringar. Versionen ligger i ``PRAGMA user_version``.

  v1  ContextKB 1.0: steg, fakta och kantbelägg lagrade som JSON i sina rader (ingen version satt).
  v2  Proveniens: ``episode_steps``/``step_events``, ``claims``/``claim_sources`` och ``edge_sources``.
      Varje härledd rad pekar på händelserna den bygger på (M2 i docs/FORSLAG.md). Kortens adresser
      och taggar blir påståenden, steg bär sina entiteter och en skuld pekar på sin händelse.

Varje migrering körs i en enda transaktion. Misslyckas något står databasen kvar i sin gamla version.
En källa som inte går att spåra i en v1-databas märks ``legacy:<id>``; sådana rader försvinner
inte när händelser rensas, bara när kortet tas bort eller vid fritextrensning.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime
from typing import Any, Dict, List, Tuple

V2_TABLES_SQL = """
    CREATE TABLE IF NOT EXISTS episode_steps (
        step_id TEXT PRIMARY KEY,
        episode_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        timestamp TEXT NOT NULL,
        heading TEXT NOT NULL,
        detail TEXT NOT NULL,
        app_name TEXT NOT NULL,
        url TEXT,
        entities_json TEXT,
        primary_key TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_steps_episode ON episode_steps(episode_id, position);

    CREATE TABLE IF NOT EXISTS step_events (
        step_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        PRIMARY KEY (step_id, event_id)
    );
    CREATE INDEX IF NOT EXISTS idx_step_events_event ON step_events(event_id);

    CREATE TABLE IF NOT EXISTS claims (
        claim_id TEXT PRIMARY KEY,
        node_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        text TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        position INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_claims_node ON claims(node_id, position);

    CREATE TABLE IF NOT EXISTS claim_sources (
        claim_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        PRIMARY KEY (claim_id, event_id)
    );
    CREATE INDEX IF NOT EXISTS idx_claim_sources_event ON claim_sources(event_id);

    CREATE TABLE IF NOT EXISTS edge_sources (
        edge_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        weight REAL NOT NULL,
        PRIMARY KEY (edge_id, event_id)
    );
    CREATE INDEX IF NOT EXISTS idx_edge_sources_event ON edge_sources(event_id);
"""

# v1-fakta hade formen "[händelsetyp@app] text". Händelsetypen avgör påståendets slag.
_FACT_RE = re.compile(r"^\[([a-z_]+)@([^\]]+)\]\s?(.*)$", re.DOTALL)
_FACT_KINDS = {
    "repo_clone": "status",
    "decision": "decision",
    "domain_goal": "outcome",
    "error_seen": "symptom",
    "code_context": "state",
}


def _parse_time(value: str):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _supports(event: Dict[str, Any], node: Dict[str, Any]) -> bool:
    """
    Nödvändiga villkor för att en v1-händelse ska ha kunnat bidra till ett kort. Varje händelse som
    rörde ett kort lade till sin app och sin session på kortet, låg mellan kortets första och
    senaste iakttagelse och bar kortets entitet. En händelse som bara råkar ha samma text, men hör
    till ett annat projekt, faller på något av villkoren.
    """
    if event["app_name"] not in node["apps"] or event["session_id"] not in node["sessions"]:
        return False
    when, first, last = event["time"], node["first"], node["last"]
    if when is not None and first is not None and last is not None:
        try:
            if not first <= when <= last:
                return False
        except TypeError:  # blandning av tidsstämplar med och utan tidszon
            pass
    prefix, _, rest = node["canonical_key"].partition(":")
    if prefix == "project":
        return (event["workspace"] or "").strip().lower() == rest
    if prefix == "repo":
        return f"github.com/{rest}" in event["haystack"]
    if prefix in ("decision", "pitfall", "goal"):
        return hashlib.sha1((event["content"] or "")[:100].lower().encode("utf-8")).hexdigest()[:8] == rest
    return True  # begrepp kan komma ur en extraktor; app, session och tid är vad som går att pröva


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def migrate_v1_to_v2(conn: sqlite3.Connection) -> Dict[str, int]:
    """Lyft en v1-databas till v2 utan att tappa innehåll. Returnerar antal flyttade rader."""
    counts = {"steps": 0, "claims": 0, "legacy_claim_sources": 0, "edge_sources": 0}
    previous_isolation = conn.isolation_level
    conn.isolation_level = None  # egen BEGIN/COMMIT så att DDL och data ligger i samma transaktion
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    try:
        for statement in V2_TABLES_SQL.split(";"):
            if statement.strip():
                cur.execute(statement)

        # Uppslag för att återfinna källhändelser till v1-text. Träffar på text räcker aldrig ensamma:
        # varje kandidat prövas mot kortet med _supports(), och en osäker träff ger källan legacy.
        by_summary: Dict[str, List[Dict[str, Any]]] = {}
        by_fact: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        by_question: Dict[str, List[Dict[str, Any]]] = {}
        by_url: Dict[str, List[Dict[str, Any]]] = {}
        by_tag: Dict[str, List[Dict[str, Any]]] = {}
        for row in cur.execute(
            "SELECT event_id, timestamp, session_id, kind, app_name, window_title, url, workspace, content, tags_json "
            "FROM events ORDER BY timestamp ASC, event_id ASC"
        ).fetchall():
            content = row["content"] or ""
            event = {
                "event_id": row["event_id"],
                "time": _parse_time(row["timestamp"]),
                "session_id": row["session_id"],
                "app_name": row["app_name"],
                "workspace": row["workspace"],
                "content": content,
                "haystack": " ".join(filter(None, [row["window_title"], row["url"], content])).lower(),
            }
            if row["url"]:
                by_url.setdefault(row["url"], []).append(event)
            for tag in json.loads(row["tags_json"] or "[]"):
                by_tag.setdefault(tag, []).append(event)
            by_summary.setdefault(content[:240], []).append(event)
            stripped = content.strip()[:220]
            by_fact.setdefault((row["kind"], row["app_name"], stripped), []).append(event)
            if row["kind"] == "agent_ask":
                by_question.setdefault(stripped, []).append(event)

        # -- Episoder: steps_json -> episode_steps + step_events --
        for ep in cur.execute("SELECT episode_id, steps_json FROM episodes").fetchall():
            for position, step in enumerate(json.loads(ep["steps_json"] or "[]")):
                step_id = _new_id("st")
                cur.execute(
                    "INSERT INTO episode_steps (step_id, episode_id, position, timestamp, heading, detail, app_name, url) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        step_id,
                        ep["episode_id"],
                        position,
                        step.get("timestamp", ""),
                        step.get("heading", ""),
                        step.get("detail", ""),
                        step.get("app_name", ""),
                        step.get("url"),
                    ),
                )
                event_id = step.get("event_id") or f"legacy:{step_id}"
                cur.execute("INSERT OR IGNORE INTO step_events (step_id, event_id) VALUES (?, ?)", (step_id, event_id))
                counts["steps"] += 1
        cur.execute(
            """
            CREATE TABLE episodes_v2 (
                episode_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                title TEXT NOT NULL,
                apps_json TEXT NOT NULL,
                entities_json TEXT NOT NULL,
                compact_summary TEXT NOT NULL,
                token_estimate INTEGER NOT NULL
            )
            """
        )
        cur.execute(
            "INSERT INTO episodes_v2 SELECT episode_id, session_id, started_at, updated_at, title, apps_json, "
            "entities_json, compact_summary, token_estimate FROM episodes"
        )
        cur.execute("DROP TABLE episodes")
        cur.execute("ALTER TABLE episodes_v2 RENAME TO episodes")

        # -- Noder: summary, facts_json, open_questions_json -> claims + claim_sources --
        def add_claim(node_id: str, position: int, kind: str, text: str, status: str, created: str, sources: List[str]) -> None:
            claim_id = _new_id("clm")
            cur.execute(
                "INSERT INTO claims (claim_id, node_id, kind, text, status, created_at, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (claim_id, node_id, kind, text, status, created, position),
            )
            if not sources:
                sources = [f"legacy:{node_id}"]
                counts["legacy_claim_sources"] += 1
            for event_id in sources:
                cur.execute("INSERT OR IGNORE INTO claim_sources (claim_id, event_id) VALUES (?, ?)", (claim_id, event_id))
            counts["claims"] += 1

        node_rows = cur.execute(
            "SELECT node_id, canonical_key, title, node_type, summary, facts_json, open_questions_json, related_urls_json, "
            "tags_json, sources_seen_json, sessions_seen_json, verification_status, first_seen, last_seen FROM knowledge_nodes"
        ).fetchall()
        for node in node_rows:
            position = 0
            status, created = node["verification_status"], node["first_seen"]
            card = {
                "canonical_key": node["canonical_key"],
                "apps": set(json.loads(node["sources_seen_json"] or "[]")),
                "sessions": set(json.loads(node["sessions_seen_json"] or "[]")),
                "first": _parse_time(node["first_seen"]),
                "last": _parse_time(node["last_seen"]),
            }

            def scoped(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                return [event for event in candidates if _supports(event, card)]

            def source_ids(candidates: List[Dict[str, Any]]) -> List[str]:
                return [event["event_id"] for event in scoped(candidates)][-10:]

            summary = node["summary"] or ""
            if summary:
                # Sammanfattningen kom från händelsen som skapade kortet, alltså den med kortets första tidpunkt.
                # Pekar inte exakt en händelse ut sig lämnas källan okänd hellre än gissad.
                candidates = scoped(by_summary.get(summary, []))
                creators = [e for e in candidates if e["time"] is not None and e["time"] == card["first"]]
                chosen = creators if len(creators) == 1 else (candidates if len(candidates) == 1 else [])
                add_claim(node["node_id"], position, "seen", summary, status, created, [e["event_id"] for e in chosen])
                position += 1
            for fact in json.loads(node["facts_json"] or "[]"):
                match = _FACT_RE.match(fact)
                if match and match.group(1) in _FACT_KINDS:
                    kind, text = _FACT_KINDS[match.group(1)], match.group(3).strip()
                    sources = source_ids(by_fact.get((match.group(1), match.group(2), text), []))
                else:
                    kind, text, sources = "state", fact.strip(), []
                if text:
                    add_claim(node["node_id"], position, kind, text, status, created, list(sources))
                    position += 1
            for question in json.loads(node["open_questions_json"] or "[]"):
                text = question.strip()
                if text:
                    add_claim(node["node_id"], position, "question", text, status, created, source_ids(by_question.get(text, [])))
                    position += 1
            canonical_url = f"https://github.com/{node['title']}" if node["node_type"] == "repository" else None
            for url in json.loads(node["related_urls_json"] or "[]"):
                if url and url != canonical_url:  # ett repos egen adress följer av namnet och lagras inte
                    add_claim(node["node_id"], position, "url", url, status, created, source_ids(by_url.get(url, [])))
                    position += 1
            for tag in json.loads(node["tags_json"] or "[]"):
                if tag and tag.strip():
                    add_claim(node["node_id"], position, "tag", tag.strip(), status, created, source_ids(by_tag.get(tag, [])))
                    position += 1
        cur.execute(
            """
            CREATE TABLE knowledge_nodes_v2 (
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
            )
            """
        )
        cur.execute(
            "INSERT INTO knowledge_nodes_v2 SELECT node_id, canonical_key, title, node_type, "
            "sources_seen_json, sessions_seen_json, verification_status, occurrence_count, decision_mentions, "
            "retrieval_hits, helpful_votes, unhelpful_votes, first_seen, last_seen, usefulness_json, usefulness_score, "
            "tier, is_evergreen FROM knowledge_nodes"
        )
        cur.execute("DROP TABLE knowledge_nodes")
        cur.execute("ALTER TABLE knowledge_nodes_v2 RENAME TO knowledge_nodes")

        # -- Kanter: evidence_json -> edge_sources (vikten fördelas jämnt över kända källor) --
        for edge in cur.execute("SELECT edge_id, weight, evidence_json FROM knowledge_edges").fetchall():
            evidence = list(dict.fromkeys(json.loads(edge["evidence_json"] or "[]"))) or [f"legacy:{edge['edge_id']}"]
            share = float(edge["weight"]) / len(evidence)
            for event_id in evidence:
                cur.execute(
                    "INSERT OR IGNORE INTO edge_sources (edge_id, event_id, weight) VALUES (?, ?, ?)",
                    (edge["edge_id"], event_id, share),
                )
                counts["edge_sources"] += 1
        cur.execute(
            """
            CREATE TABLE knowledge_edges_v2 (
                edge_id TEXT PRIMARY KEY,
                source_node_id TEXT NOT NULL,
                target_node_id TEXT NOT NULL,
                relation TEXT NOT NULL,
                weight REAL NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(source_node_id, target_node_id, relation)
            )
            """
        )
        cur.execute(
            "INSERT INTO knowledge_edges_v2 SELECT edge_id, source_node_id, target_node_id, relation, weight, updated_at "
            "FROM knowledge_edges"
        )
        cur.execute("DROP TABLE knowledge_edges")
        cur.execute("ALTER TABLE knowledge_edges_v2 RENAME TO knowledge_edges")

        # -- Skulder: peka på händelsen de härleddes ur (okänd för v1-rader) --
        debt_columns = {row[1] for row in cur.execute("PRAGMA table_info(communication_debt)").fetchall()}
        if debt_columns and "source_event_id" not in debt_columns:
            cur.execute("ALTER TABLE communication_debt ADD COLUMN source_event_id TEXT")

        cur.execute("PRAGMA user_version = 2")
        cur.execute("COMMIT")
    except Exception:
        cur.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = previous_isolation
    return counts
