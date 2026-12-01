# -*- coding: utf-8 -*-
"""
Fluent, feltolerant och deterministisk ingestion-pipeline (inspirerad av SIE-X pipeline.py).

Stegordning:
  1. GateStep                       -> Tillämpar CapturePolicy och maskerar alla fält. Avbryter vid fel.
  2. DeduplicateStep                -> Filtrerar identiska dubbletter (jämför maskerad mot lagrad text)
  3. PersistEventStep               -> Sparar den godkända händelsen + shard. Avbryter vid fel.
  4. EntityAndSignalExtractionStep  -> Extraherar GitHub-repon, projekt, beslut, fallgropar (+ valfri SIE-X)
  5. EpisodeSegmentationStep        -> Bygger rubricerad presens-episod + synkar present_context.md
  6. KnowledgeDistillationStep      -> Uppdaterar noder, grafkanter, PageRank & usefulness + evergreen_kb.md
  7. CommunicationDebtDetectorStep  -> Mäter kommunikationsskuld vid handoffs/beslut

Grinden står först så att ingen omaskerad eller ogodkänd händelse når ett steg som läser eller
skriver lagret. Ett steg med ``abort_on_error = True`` stoppar hela intaget om det kastar.

Motorn kör hela pipelinen i en transaktion per händelse, och varje steg i ett eget delsteg
(savepoint): ett steg som kastar lämnar inga halva skrivningar efter sig. Filer skrivs först när
transaktionen är genomförd, via ``ctx.post_commit``. PageRank beräknas i underhållet; intaget
använder kortets senast kända centralitet.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .comm_debt import CommunicationDebtAuditor
from .config import ContextEngineConfig
from .memory_files import MemoryFileManager
from .models import (
    ClaimKind,
    CommunicationDebtRecord,
    Episode,
    EpisodeStep,
    EventKind,
    KnowledgeEdge,
    KnowledgeNode,
    NodeType,
    PolicyDecision,
    RawContextEvent,
    RuleAction,
    VerificationStatus,
    estimate_tokens,
)
from .policy import CapturePolicy
from .store import SQLiteContextKnowledgeStore
from .usefulness import UsefulnessScorer

logger = logging.getLogger(__name__)


@dataclass
class IngestPipelineContext:
    """Delad kontext som flödar genom varje pipeline-steg."""

    event: RawContextEvent
    store: SQLiteContextKnowledgeStore
    policy: CapturePolicy
    scorer: UsefulnessScorer
    auditor: CommunicationDebtAuditor
    memory_files: MemoryFileManager
    config: ContextEngineConfig

    accepted: bool = True
    deduplicated: bool = False
    aborted_by: Optional[str] = None
    policy_decision: Optional[PolicyDecision] = None
    redacted_types: List[str] = field(default_factory=list)
    extracted_entities: List[Tuple[str, str, NodeType]] = field(default_factory=list)
    active_episode: Optional[Episode] = None
    touched_nodes: List[KnowledgeNode] = field(default_factory=list)
    detected_debt: Optional[CommunicationDebtRecord] = None
    errors: List[str] = field(default_factory=list)
    timings: Dict[str, float] = field(default_factory=dict)
    # Filskrivningar som ska ske först när händelsens transaktion är genomförd.
    post_commit: List[Callable[[], None]] = field(default_factory=list)
    duplicate_event: bool = False
    previous_primary_key: Optional[str] = None


@dataclass
class IngestPipelineResult:
    """Strukturerat, JSON-serialiserbart resultat från ContextPipeline.run()."""

    pipeline_name: str
    event_id: str
    accepted: bool
    deduplicated: bool
    rejection_reason: Optional[str]
    redacted_types: List[str]
    episode_id: Optional[str]
    touched_node_keys: List[str]
    detected_debt_id: Optional[str]
    debt_verdict: Optional[str]
    steps_executed: List[str]
    timings: Dict[str, float]
    errors: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pipeline_name": self.pipeline_name,
            "event_id": self.event_id,
            "accepted": self.accepted,
            "deduplicated": self.deduplicated,
            "rejection_reason": self.rejection_reason,
            "redacted_types": self.redacted_types,
            "episode_id": self.episode_id,
            "touched_node_keys": self.touched_node_keys,
            "detected_debt_id": self.detected_debt_id,
            "debt_verdict": self.debt_verdict,
            "steps_executed": self.steps_executed,
            "timings": self.timings,
            "errors": self.errors,
        }


# Vilket kort ett steg främst handlar om: det mest specifika först, sammanhanget (projekt, begrepp) sist.
_PRIMARY_ORDER = (
    NodeType.REPOSITORY,
    NodeType.URL_RESOURCE,
    NodeType.TOOL,
    NodeType.DECISION,
    NodeType.PITFALL,
    NodeType.DOMAIN_GOAL,
    NodeType.PROJECT,
    NodeType.CONCEPT,
    NodeType.PERSON_OR_AGENT,
)


def primary_entity_key(entities: List[Tuple[str, str, NodeType]]) -> Optional[str]:
    """Nyckeln till den entitet en händelse främst handlar om (deterministiskt), eller None."""
    if not entities:
        return None
    return min(entities, key=lambda e: (_PRIMARY_ORDER.index(e[2]) if e[2] in _PRIMARY_ORDER else len(_PRIMARY_ORDER), e[0]))[0]


class IngestStep(ABC):
    # True = ett undantag i steget avvisar händelsen och stoppar pipelinen (fail-closed).
    abort_on_error: bool = False

    def __init__(self, name: Optional[str] = None) -> None:
        self._name = name or self.__class__.__name__

    @property
    def name(self) -> str:
        return self._name

    def validate(self) -> bool:
        return True

    @abstractmethod
    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext: ...


class DeduplicateStep(IngestStep):
    """Stoppar identiska fönsterbyten/flikstudsar inom ``dedup_window_seconds``."""

    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext:
        # Idempotens: en händelse som redan är lagrad (samma event_id) tas aldrig emot en gång till.
        if ctx.store.has_event(ctx.event.event_id):
            ctx.accepted = False
            ctx.duplicate_event = True
            return ctx
        prev = ctx.store.get_latest_event(ctx.event.session_id)
        if prev is None:
            return ctx
        delta = (ctx.event.timestamp - prev.timestamp).total_seconds()
        same_signature = (
            prev.app_name == ctx.event.app_name
            and prev.kind == ctx.event.kind
            and prev.window_title == ctx.event.window_title
            and prev.url == ctx.event.url
            and prev.content == ctx.event.content
        )
        if same_signature and 0 <= delta <= ctx.config.dedup_window_seconds:
            ctx.accepted = False
            ctx.deduplicated = True
        return ctx


class GateStep(IngestStep):
    """
    Grinden: evaluerar CapturePolicy och maskerar samtliga fält. Skriver ingenting.

    Står först i pipelinen och avbryter vid fel, så att en händelse som inte gått igenom
    policy och maskering aldrig når lagret (M1 i docs/FORSLAG.md).
    """

    abort_on_error = True

    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext:
        decision = ctx.policy.evaluate(ctx.event)
        ctx.policy_decision = decision
        if not decision.allowed:
            ctx.accepted = False
            return ctx

        if ctx.config.redact_secrets_by_default or decision.action == RuleAction.REDACT_ONLY:
            ctx.redacted_types = ctx.policy.redact_event(ctx.event)
            decision.redacted_fields = ctx.redacted_types
        return ctx


class PersistEventStep(IngestStep):
    """Sparar den godkända, maskerade händelsen. Går den inte att spara byggs inget ovanpå den."""

    abort_on_error = True

    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext:
        if not ctx.accepted:
            return ctx
        ctx.store.save_event(ctx.event)
        event = ctx.event
        ctx.post_commit.append(lambda: ctx.memory_files.append_event_to_shard(event))
        return ctx


class EntityAndSignalExtractionStep(IngestStep):
    """Extraherar kanoniska entiteter och stöder valfri SIE-X-extractor."""

    # Fångar både https://github.com/ägare/repo och git@github.com:ägare/repo(.git).
    GITHUB_REPO_RE = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.IGNORECASE)
    # Första ledet i adresser som inte är repon.
    SKIP_GH_ROOTS = frozenset({
        "trending", "topics", "search", "explore", "settings", "login", "notifications", "orgs", "features",
        "marketplace", "sponsors", "apps", "about", "pricing", "collections", "users", "enterprise", "new",
        "codespaces", "pulls", "issues", "account", "organizations", "join", "site", "security",
    })

    def __init__(self, siex_extractor: Optional[Any] = None) -> None:
        super().__init__(name="EntityAndSignalExtractionStep")
        self._siex_extractor = siex_extractor

    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext:
        if not ctx.accepted:
            return ctx

        evt = ctx.event
        combined = " ".join(filter(None, [evt.window_title, evt.url or "", evt.content]))
        entities: Dict[str, Tuple[str, NodeType]] = {}

        for m in self.GITHUB_REPO_RE.finditer(combined):
            slug = m.group(1).rstrip("/.,;:!?").lower()
            if slug.endswith(".git"):
                slug = slug[:-4]
            if slug.split("/")[0] not in self.SKIP_GH_ROOTS:
                entities[f"repo:{slug}"] = (slug, NodeType.REPOSITORY)

        if evt.workspace:
            ws = evt.workspace.strip()
            entities[f"project:{ws.lower()}"] = (ws, NodeType.PROJECT)

        if evt.kind == EventKind.DECISION:
            h = hashlib.sha1(evt.content[:100].lower().encode("utf-8")).hexdigest()[:8]
            entities[f"decision:{h}"] = (evt.content[:72] or "Beslut", NodeType.DECISION)
        elif evt.kind == EventKind.ERROR_SEEN:
            h = hashlib.sha1(evt.content[:100].lower().encode("utf-8")).hexdigest()[:8]
            entities[f"pitfall:{h}"] = (evt.content[:72] or "Fallgrop", NodeType.PITFALL)
        elif evt.kind == EventKind.DOMAIN_GOAL:
            h = hashlib.sha1(evt.content[:100].lower().encode("utf-8")).hexdigest()[:8]
            entities[f"goal:{h}"] = (evt.content[:72] or "Domänmål / DoD", NodeType.DOMAIN_GOAL)

        meta = evt.metadata or {}
        # Ett repo på en annan värd än GitHub (klon i terminalen, git-insamlaren).
        host_repo = re.match(r"^https?://([^/]+)/(.+)$", str(meta.get("repo_url") or ""))
        if host_repo and host_repo.group(1).lower() != "github.com":
            slug = f"{host_repo.group(1)}/{host_repo.group(2)}".rstrip("/").lower()
            entities[f"repo:{slug}"] = (slug, NodeType.REPOSITORY)
        # En sida du läst (vistelsetid över gränsen) och som inte är ett repo blir en egen resurs.
        if meta.get("read") and evt.url and not any(t == NodeType.REPOSITORY for _, t in entities.values()):
            try:
                parts = urlsplit(evt.url)
                locator = (parts.netloc.rsplit("@", 1)[-1] + parts.path).rstrip("/").lower()
            except ValueError:
                locator = ""
            if locator:
                entities[f"url:{locator}"] = (evt.window_title.strip() or locator, NodeType.URL_RESOURCE)
        # Ett verktyg du använt upprepade gånger i terminalen.
        tool = str(meta.get("tool") or "").strip().lower()
        if tool:
            entities[f"tool:{tool}"] = (tool, NodeType.TOOL)

        for tag in evt.tags:
            tc = tag.strip().lower()
            if len(tc) >= 2:
                entities[f"concept:{tc}"] = (tag.strip(), NodeType.CONCEPT)

        if self._siex_extractor is not None and ctx.config.enable_siex_bridge and len(evt.content) >= 25:
            try:
                for kw in self._siex_extractor.extract(evt.content, top_k=5):
                    kw_text = getattr(kw, "text", str(kw)).strip()
                    if len(kw_text) >= 3:
                        entities.setdefault(f"concept:{kw_text.lower()}", (kw_text, NodeType.CONCEPT))
            except Exception as exc:
                ctx.errors.append(f"SIE-X bridge skipped: {exc}")

        ctx.extracted_entities = [(k, title, ntype) for k, (title, ntype) in sorted(entities.items())]
        return ctx


class EpisodeSegmentationStep(IngestStep):
    """Bygger rubricerad presens-episod + synkar lokal ``present_context.md``."""

    KIND_HEADINGS: Dict[EventKind, str] = {
        EventKind.APP_SWITCH: "Byte av kontext",
        EventKind.URL_VISIT: "Besöker sida",
        EventKind.SEARCH_QUERY: "Sökning",
        EventKind.REPO_EXPLORE: "Undersöker repo",
        EventKind.REPO_CLONE: "Klonar repo",
        EventKind.AGENT_ASK: "Ask-agent (presens)",
        EventKind.AGENT_HANDOFF: "Agent-överlämning",
        EventKind.CODE_CONTEXT: "IDE-arbete",
        EventKind.DECISION: "Beslut",
        EventKind.ERROR_SEEN: "Fel / fallgrop",
        EventKind.DOMAIN_GOAL: "Domänmål / DoD",
        EventKind.NOTE: "Anteckning",
    }

    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext:
        if not ctx.accepted:
            return ctx

        evt = ctx.event
        latest = ctx.store.get_latest_episode(evt.session_id)
        start_new = (
            latest is None
            or (evt.timestamp - latest.updated_at).total_seconds() > ctx.config.episode_gap_seconds
            or len(latest.steps) >= ctx.config.max_events_per_episode
        )

        heading = f"{self.KIND_HEADINGS.get(evt.kind, evt.kind.value)} ({evt.app_name})"
        detail = evt.content.strip() or evt.window_title.strip() or (evt.url or evt.app_name)
        step = EpisodeStep(
            timestamp=evt.timestamp,
            heading=heading,
            detail=detail[:240],
            app_name=evt.app_name,
            url=evt.url,
            event_ids=[evt.event_id],
        )

        entity_titles = [title for _, title, _ in ctx.extracted_entities]
        step.entities = list(entity_titles)
        step.primary_key = primary_entity_key(ctx.extracted_entities)
        # Det närmast föregående steget i samma episod som handlade om något.
        ctx.previous_primary_key = (
            None if start_new else next((s.primary_key for s in reversed(latest.steps) if s.primary_key), None)
        )
        if start_new:
            episode = Episode(
                session_id=evt.session_id,
                started_at=evt.timestamp,
                updated_at=evt.timestamp,
                title=entity_titles[0] if entity_titles else f"Arbetsflöde i {evt.app_name}",
                apps_involved=[evt.app_name],
                entities=entity_titles,
                steps=[step],
            )
        else:
            assert latest is not None
            episode = latest
            episode.updated_at = evt.timestamp
            if evt.app_name not in episode.apps_involved:
                episode.apps_involved.append(evt.app_name)
            for et in entity_titles:
                if et not in episode.entities:
                    episode.entities.append(et)
            episode.steps.append(step)
            if episode.entities:
                episode.title = " → ".join(episode.entities[:3])

        episode.compact_summary = episode.render_compact()
        episode.token_estimate = estimate_tokens(episode.compact_summary, ctx.config.chars_per_token_estimate)
        ctx.store.upsert_episode(episode)
        ctx.active_episode = episode

        if ctx.memory_files.enabled:

            def sync_present() -> None:
                recent = ctx.store.get_recent_episodes(
                    minutes=ctx.config.present_window_minutes,
                    session_id=evt.session_id,
                    reference_time=evt.timestamp,
                )
                ctx.memory_files.sync_present_context(recent, ctx.config.present_window_minutes)

            ctx.post_commit.append(sync_present)
        return ctx


class KnowledgeDistillationStep(IngestStep):
    """
    Förvandlar händelsen till grafkopplade, poängsatta kunskapsnoder.

    Varje händelse lägger exakt ett påstående på varje berört kort, med händelsen som källa:
    en fråga, en handling (se ``FACT_KINDS``) eller annars en iakttagelse. Påståendets status
    följer aktören: agentens händelser ger ``claimed``, dina ger ``observed``.
    """

    FACT_KINDS: Dict[EventKind, ClaimKind] = {
        EventKind.REPO_CLONE: ClaimKind.STATUS,
        EventKind.DECISION: ClaimKind.DECISION,
        EventKind.DOMAIN_GOAL: ClaimKind.OUTCOME,
        EventKind.ERROR_SEEN: ClaimKind.SYMPTOM,
        EventKind.CODE_CONTEXT: ClaimKind.STATE,
    }

    # Fler entiteter än så i en händelse kopplas i stjärna mot händelsens främsta kort.
    MAX_PAIRWISE_ENTITIES = 6

    # Händelsetyp -> (kortet handlingen gäller, relation till projektet i samma händelse, vikt).
    ACTION_RELATIONS: Dict[EventKind, Tuple[NodeType, str, float]] = {
        EventKind.REPO_CLONE: (NodeType.REPOSITORY, "CLONED_INTO", 1.6),
        EventKind.DECISION: (NodeType.DECISION, "DECIDED_IN", 1.6),
        EventKind.DOMAIN_GOAL: (NodeType.DOMAIN_GOAL, "GOAL_OF", 1.6),
        EventKind.ERROR_SEEN: (NodeType.PITFALL, "SEEN_IN", 1.0),
    }

    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext:
        if not ctx.accepted or not ctx.extracted_entities:
            return ctx

        evt = ctx.event
        touched: List[KnowledgeNode] = []
        reindex: Dict[str, bool] = {}  # sökindexet skrivs bara om för kort vars indexerade text ändrats
        by_agent = evt.actor.startswith("agent:")
        claim_status = VerificationStatus.AGENT_CLAIMED if by_agent else VerificationStatus.OBSERVED
        text = evt.content.strip()

        for canonical_key, title, node_type in ctx.extracted_entities:
            # Intaget lägger bara till: kortet läses utan påståendenas källor.
            existing = ctx.store.get_node_by_key(canonical_key, with_sources=False)
            indexed_before = None if existing is None else (existing.summary, tuple(existing.facts), tuple(existing.tags))
            if existing is None:
                node = KnowledgeNode(
                    node_id=f"node_{hashlib.sha1(canonical_key.encode('utf-8')).hexdigest()[:12]}",
                    canonical_key=canonical_key,
                    title=title,
                    node_type=node_type,
                    sources_seen=[evt.app_name],
                    sessions_seen=[evt.session_id],
                    first_seen=evt.timestamp,
                    last_seen=evt.timestamp,
                    verification_status=claim_status,
                )
            else:
                node = existing
                node.occurrence_count += 1
                node.last_seen = evt.timestamp
                if evt.app_name not in node.sources_seen:
                    node.sources_seen.append(evt.app_name)
                if evt.session_id not in node.sessions_seen:
                    node.sessions_seen.append(evt.session_id)

            fact_kind = self.FACT_KINDS.get(evt.kind)
            if evt.kind == EventKind.AGENT_ASK and text:
                node.add_claim(ClaimKind.QUESTION, text[:220], claim_status, evt.event_id, evt.timestamp)
            elif fact_kind is not None:
                node.add_claim(
                    fact_kind,
                    text[:220] or f"{evt.kind.value} i {evt.app_name}",
                    claim_status,
                    evt.event_id,
                    evt.timestamp,
                )
                if evt.kind in (EventKind.REPO_CLONE, EventKind.DECISION, EventKind.DOMAIN_GOAL):
                    node.decision_mentions += 1
                    # Din egen handling lyfter ett kort som hittills bara vilat på påståenden.
                    # En agents händelse ändrar aldrig kortets status, och bekräftat förblir bekräftat.
                    if not by_agent and node.verification_status in (
                        VerificationStatus.AGENT_CLAIMED,
                        VerificationStatus.ASSUMED,
                    ):
                        node.verification_status = VerificationStatus.OBSERVED
            else:
                node.add_claim(
                    ClaimKind.SEEN,
                    text[:240] or f"Observerad i {evt.app_name}",
                    claim_status,
                    evt.event_id,
                    evt.timestamp,
                )

            # Adress och taggar är också påståenden, så att de försvinner med sin händelse.
            # Ett repos egen adress följer av dess namn och behöver ingen källa.
            if evt.url and node_type != NodeType.REPOSITORY:
                node.add_claim(ClaimKind.URL, evt.url, claim_status, evt.event_id, evt.timestamp)
            for tag in evt.tags:
                if tag.strip():
                    node.add_claim(ClaimKind.TAG, tag.strip(), claim_status, evt.event_id, evt.timestamp)

            reindex[canonical_key] = indexed_before != (node.summary, tuple(node.facts), tuple(node.tags))
            touched.append(node)

        # Korten skrivs en gång, sist i steget. Fram till dess slås de upp här.
        local = {node.canonical_key: node for node in touched}

        def link(source: KnowledgeNode, target_id: str, relation: str, weight: float, source_id: Optional[str] = None) -> None:
            ctx.store.upsert_edge(
                KnowledgeEdge(
                    source_node_id=source_id or source.node_id,
                    target_node_id=target_id,
                    relation=relation,
                    weight=weight,
                    evidence_event_ids=[evt.event_id],
                    updated_at=evt.timestamp,
                )
            )

        # En kant skapas bara för det händelsen själv visar. Tre slag:
        primary_key = primary_entity_key(ctx.extracted_entities)
        primary = local.get(primary_key) if primary_key else None

        # 1. Samförekomst: entiteterna stod i samma händelse. Vid många entiteter kopplas var och en
        #    till händelsens främsta kort i stället för till alla andra.
        if len(touched) <= self.MAX_PAIRWISE_ENTITIES:
            pairs = [(touched[i], touched[j]) for i in range(len(touched)) for j in range(i + 1, len(touched))]
        else:
            pairs = [(primary, other) for other in touched if primary is not None and other is not primary]
        for left, right in pairs:
            src_id, tgt_id = sorted([left.node_id, right.node_id])
            link(left, tgt_id, "CO_OCCURRED_IN_EVENT", 1.0, source_id=src_id)

        # 2. Handling: händelsen säger vad som gjordes med vad (t.ex. ett repo klonades in i ett projekt).
        action = self.ACTION_RELATIONS.get(evt.kind)
        if action is not None:
            subject_type, relation, weight = action
            for subject in touched:
                if subject.node_type != subject_type:
                    continue
                for project in touched:
                    if project.node_type == NodeType.PROJECT and project is not subject:
                        link(subject, project.node_id, relation, weight)

        # 3. Följd: steget närmast före i samma episod handlade om ett annat kort.
        previous_key = ctx.previous_primary_key
        if primary is not None and previous_key and previous_key != primary.canonical_key:
            ref = None if previous_key in local else ctx.store.get_node_ref(previous_key)
            previous_id = local[previous_key].node_id if previous_key in local else (ref["node_id"] if ref else None)
            if previous_id:
                link(primary, primary.node_id, "FOLLOWED_BY", 0.75, source_id=previous_id)

        # Centraliteten räknas om i underhållet (hela grafen). Här används kortets senast kända värde;
        # ett nytt kort har 0 tills nästa underhåll.
        threshold = ctx.config.canonical_threshold
        newly_canonical = False
        for node in touched:
            before = node.usefulness.composite_score
            deg = ctx.store.get_node_degree(node.node_id, cap=4)  # poängen räknar högst fyra kanter
            node.usefulness = ctx.scorer.score(
                node, degree=deg, centrality=node.usefulness.graph_centrality, now=evt.timestamp
            )
            newly_canonical = newly_canonical or (before < threshold <= node.usefulness.composite_score)
            node.is_evergreen = node.usefulness.composite_score >= ctx.config.evergreen_threshold
            ctx.store.upsert_node(node, reindex=reindex[node.canonical_key])

        ctx.touched_nodes = touched

        # evergreen_kb.md skrivs om när ett kort just kvalat in dit; i övrigt sköter underhållet filen.
        if ctx.memory_files.enabled and newly_canonical:
            ctx.post_commit.append(
                lambda: ctx.memory_files.sync_evergreen_kb(
                    ctx.store.get_top_nodes(limit=25, min_usefulness=ctx.config.canonical_threshold)
                )
            )
        return ctx


class CommunicationDebtDetectorStep(IngestStep):
    """Kör den systematiska kommunikationsskuldsrevisorn på handoffs och beslut."""

    async def execute(self, ctx: IngestPipelineContext) -> IngestPipelineContext:
        if not ctx.accepted:
            return ctx
        evt = ctx.event
        meta = evt.metadata or {}
        if evt.kind != EventKind.AGENT_HANDOFF and not meta.get("target_actor"):
            return ctx

        # En bevakad fil granskas på sitt innehåll, inte på händelsens korta beskrivning.
        text = evt.content
        audit_file = meta.get("audit_file")
        artifact_ref = str(meta.get("artifact_ref", evt.url or evt.window_title or "prompt_handoff"))
        if audit_file:
            try:
                text = Path(str(audit_file)).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return ctx
            # En ny granskning av samma fil ersätter den förra, även när filen nu är godkänd.
            ctx.store.resolve_debts_for_artifact(artifact_ref)

        record = ctx.auditor.audit_text(
            text,
            workspace=evt.workspace or "global",
            source_actor=evt.actor,
            target_actor=str(meta.get("target_actor", "agent:executor")),
            artifact_ref=artifact_ref,
            artifact_lines=int(meta["artifact_lines"]) if "artifact_lines" in meta else None,
            written_by_other_agent=bool(meta.get("written_by_other_agent", True)),
            expected_read_coverage=(
                float(meta["expected_read_coverage"]) if "expected_read_coverage" in meta else None
            ),
        )
        if record.verdict != "PASS":
            record.source_event_id = evt.event_id
            ctx.store.save_comm_debt(record)
            ctx.detected_debt = record
        return ctx


class ContextPipeline:
    """Fluent, feltolerant pipeline-orkestrerare."""

    def __init__(self, name: str = "context-kb-v1") -> None:
        self._name = name
        self._steps: List[IngestStep] = []

    def add_step(self, step: IngestStep) -> "ContextPipeline":
        self._steps.append(step)
        return self

    def remove_step(self, name: str) -> "ContextPipeline":
        self._steps = [s for s in self._steps if s.name != name]
        return self

    def describe(self) -> str:
        lines = [f"ContextPipeline: {self._name!r} ({len(self._steps)} steg)"]
        for i, step in enumerate(self._steps, start=1):
            lines.append(f"  {i:2d}. {step.name:<34s} [{'OK' if step.validate() else 'INVALID'}]")
        return "\n".join(lines)

    async def run(self, ctx: IngestPipelineContext) -> IngestPipelineResult:
        executed: List[str] = []
        for step in self._steps:
            if not step.validate():
                ctx.errors.append(f"{step.name} hoppades över (validate=False)")
                continue
            t0 = time.perf_counter()
            try:
                with ctx.store.savepoint():
                    ctx = await step.execute(ctx)
                executed.append(step.name)
            except Exception as exc:
                msg = f"{step.name} misslyckades: {type(exc).__name__}: {exc}"
                ctx.errors.append(msg)
                if step.abort_on_error:
                    ctx.accepted = False
                    ctx.aborted_by = step.name
                    logger.error("%s — händelsen avvisas", msg)
                else:
                    logger.error(msg, exc_info=True)
            finally:
                ctx.timings[step.name] = round(time.perf_counter() - t0, 5)
            if not ctx.accepted:
                break

        rejection_reason = None
        if ctx.aborted_by:
            rejection_reason = f"step_error:{ctx.aborted_by}"
        elif ctx.duplicate_event:
            rejection_reason = "duplicate_event_id"
        elif ctx.deduplicated:
            rejection_reason = "deduplicated"
        elif ctx.policy_decision and not ctx.policy_decision.allowed:
            rejection_reason = ctx.policy_decision.matched_rule_id

        return IngestPipelineResult(
            pipeline_name=self._name,
            event_id=ctx.event.event_id,
            accepted=ctx.accepted,
            deduplicated=ctx.deduplicated,
            rejection_reason=rejection_reason,
            redacted_types=list(ctx.redacted_types),
            episode_id=ctx.active_episode.episode_id if ctx.active_episode else None,
            touched_node_keys=[n.canonical_key for n in ctx.touched_nodes],
            detected_debt_id=ctx.detected_debt.debt_id if ctx.detected_debt else None,
            debt_verdict=ctx.detected_debt.verdict if ctx.detected_debt else None,
            steps_executed=executed,
            timings=dict(ctx.timings),
            errors=list(ctx.errors),
        )
