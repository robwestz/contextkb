# -*- coding: utf-8 -*-
"""
Kärnmodeller för ContextKB (Pydantic v2, inspirerad av SIE-X core/models.py).

Samtliga modeller är strikt validerade, JSON-serialiserbara och används genomgående
i databas, pipeline, policy-motor, kommunikationsskuldsrevisor, HTTP-API och CLI.
"""

from __future__ import annotations

import math
import re
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, PrivateAttr, computed_field, field_validator


def utc_now() -> datetime:
    """Returnera aktuell UTC-tidpunkt."""
    return datetime.now(timezone.utc)


def estimate_tokens(text: str, chars_per_token: float = 3.8) -> int:
    """Deterministisk, beroendefri tokenestimering för hård budgetkontroll."""
    if not text:
        return 0
    return max(1, int(math.ceil(len(text) / max(1.0, chars_per_token))))


class ContextSourceType(str, Enum):
    IDE = "ide"
    BROWSER = "browser"
    TERMINAL = "terminal"
    CHAT_AGENT = "chat_agent"
    CLIPBOARD = "clipboard"
    DOCUMENT = "document"
    SYSTEM = "system"


class EventKind(str, Enum):
    APP_SWITCH = "app_switch"
    URL_VISIT = "url_visit"
    SEARCH_QUERY = "search_query"
    REPO_EXPLORE = "repo_explore"
    REPO_CLONE = "repo_clone"
    AGENT_ASK = "agent_ask"
    AGENT_HANDOFF = "agent_handoff"
    CODE_CONTEXT = "code_context"
    DECISION = "decision"
    ERROR_SEEN = "error_seen"
    DOMAIN_GOAL = "domain_goal"
    NOTE = "note"


class RuleAction(str, Enum):
    INCLUDE = "include"
    EXCLUDE = "exclude"
    REDACT_ONLY = "redact_only"


class NodeType(str, Enum):
    REPOSITORY = "repository"
    TOOL = "tool"
    CONCEPT = "concept"
    PROJECT = "project"
    DECISION = "decision"
    PITFALL = "pitfall"
    DOMAIN_GOAL = "domain_goal"
    URL_RESOURCE = "url_resource"
    PERSON_OR_AGENT = "person_or_agent"


class KnowledgeTier(str, Enum):
    """Deterministisk livscykelstatus i kunskapsbasen."""

    EPHEMERAL = "ephemeral"    # < 0.35: tillfälligt brus, tas inte med i standard-KB
    ACTIVE = "active"          # 0.35 – 0.54: aktivt arbetsmaterial
    CANONICAL = "canonical"    # 0.55 – 0.71: tvärkontextuell eller beslutsbunden kunskap
    EVERGREEN = "evergreen"    # >= 0.72: långsiktigt högnyttig kunskap (synkas till evergreen_kb.md)


class VerificationStatus(str, Enum):
    OBSERVED = "observed"
    USER_CONFIRMED = "confirmed"
    AGENT_CLAIMED = "claimed"
    ASSUMED = "assumed"
    SUPERSEDED = "superseded"


# Sessionsnamn som betyder "motorn bestämmer". Insamlare anger ingen egen session; de äldre fasta
# namnen står med så att befintliga insamlare och tillägg fungerar oförändrade.
AUTO_SESSION_IDS = frozenset({"", "auto", "default_session", "desktop_session", "browser_live"})
# Ett sessions-id som motorn skapat: ses_ + 12 hextecken. Det är ingen fångad text.
GENERATED_SESSION_RE = re.compile(r"^ses_[0-9a-f]{12}$")


class ClaimKind(str, Enum):
    """
    Påståendeslag (docs/FORSLAG.md avsnitt 6).

    Här finns de slag som intaget skapar deterministiskt. Slagen som förgyllningen skapar
    läggs till i fas 4, tillsammans med sin källa.
    """

    SEEN = "seen"            # rå iakttagelse: ämnet förekom i en händelse
    QUESTION = "question"    # fråga ställd om ämnet (agent_ask)
    STATUS = "status"        # handling som ändrar ämnets läge (repo_clone)
    DECISION = "decision"    # beslut (decision)
    OUTCOME = "outcome"      # observerbart utfall som ska nås (domain_goal)
    SYMPTOM = "symptom"      # fel som setts (error_seen)
    STATE = "state"          # arbetsläge i ett projekt (code_context)
    URL = "url"              # adress som händelsen knyter till ämnet
    TAG = "tag"              # tagg som händelsen bar


# Starkare status vinner när samma påstående får en ny källa.
_STATUS_RANK = {
    VerificationStatus.SUPERSEDED: 0,
    VerificationStatus.ASSUMED: 1,
    VerificationStatus.AGENT_CLAIMED: 2,
    VerificationStatus.OBSERVED: 3,
    VerificationStatus.USER_CONFIRMED: 4,
}

# Högst antal påståenden per kort för slag som annars växer med varje händelse.
CLAIM_CAPS = {ClaimKind.SEEN: 20, ClaimKind.STATE: 20, ClaimKind.URL: 20}
# Högst antal källhändelser per påstående; de senaste behålls.
MAX_SOURCES_PER_CLAIM = 10
# Slag som bär kortets metadata och därför inte räknas som fakta.
_NON_FACT_KINDS = (ClaimKind.SEEN, ClaimKind.QUESTION, ClaimKind.URL, ClaimKind.TAG)


class Claim(BaseModel):
    """Ett påstående på ett kort. Varje påstående pekar på händelserna det bygger på."""

    claim_id: str = Field(default_factory=lambda: f"clm_{uuid.uuid4().hex[:12]}")
    kind: ClaimKind
    text: str
    status: VerificationStatus = VerificationStatus.OBSERVED
    created_at: datetime = Field(default_factory=utc_now)
    source_event_ids: List[str] = Field(default_factory=list)
    # False när påståendet lästs utan sina källor (intaget). Då är source_event_ids tom utan att betyda
    # "inga källor", och nya källor köas på kortet i stället.
    _sources_known: bool = PrivateAttr(default=True)


class RawContextEvent(BaseModel):
    """En enskild händelse i användarens stream-of-consciousness."""

    event_id: str = Field(default_factory=lambda: f"evt_{uuid.uuid4().hex[:12]}")
    timestamp: datetime = Field(default_factory=utc_now)
    session_id: str = Field(default="default_session")
    source_type: ContextSourceType
    kind: EventKind
    app_name: str = Field(..., min_length=1)
    profile_name: Optional[str] = None
    window_title: str = ""
    is_incognito: bool = False
    url: Optional[str] = None
    workspace: Optional[str] = None
    content: str = Field(default="", max_length=20000)
    actor: str = "user"
    language: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("timestamp")
    @classmethod
    def _normalize_timestamp(cls, v: datetime) -> datetime:
        """Lagra alltid UTC. En tidsstämpel utan tidszon tolkas som UTC."""
        if v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc)

    @field_validator("app_name")
    @classmethod
    def _normalize_app(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not cleaned:
            raise ValueError("app_name får inte vara tomt")
        return cleaned


class PolicyDecision(BaseModel):
    """Deterministiskt, spårbart beslut från policy-motorn."""

    allowed: bool
    action: RuleAction
    matched_rule_id: str
    reason: str
    redacted_fields: List[str] = Field(default_factory=list)


class EpisodeStep(BaseModel):
    """Kompakt, rubricerad rad i presens-kontexten. Pekar på händelserna steget bygger på."""

    step_id: str = Field(default_factory=lambda: f"st_{uuid.uuid4().hex[:12]}")
    timestamp: datetime
    heading: str
    detail: str
    app_name: str
    url: Optional[str] = None
    event_ids: List[str] = Field(default_factory=list)
    # Entiteter som stegets händelser bar. None = okänt (steg migrerat från v1).
    entities: Optional[List[str]] = None
    # Nyckeln till kortet steget främst handlar om (None om steget saknar entiteter).
    primary_key: Optional[str] = None


class Episode(BaseModel):
    """Rubricerad arbetsepisod för rullande presens-kontext."""

    episode_id: str = Field(default_factory=lambda: f"ep_{uuid.uuid4().hex[:10]}")
    session_id: str
    started_at: datetime
    updated_at: datetime
    title: str
    apps_involved: List[str] = Field(default_factory=list)
    entities: List[str] = Field(default_factory=list)
    steps: List[EpisodeStep] = Field(default_factory=list)
    compact_summary: str = ""
    token_estimate: int = 0

    def render_compact(self) -> str:
        lines = [
            f"### Episod: {self.title} ({self.started_at.strftime('%H:%M')}–{self.updated_at.strftime('%H:%M')})"
        ]
        for step in self.steps:
            url_part = f" | {step.url}" if step.url and step.url not in step.detail else ""
            lines.append(
                f"- [{step.timestamp.strftime('%H:%M:%S')}] **{step.heading}**: {step.detail}{url_part}"
            )
        return "\n".join(lines)


class UsefulnessBreakdown(BaseModel):
    """Transparent sexdimensionell nedbrytning av varför en kunskapsnod har sitt värde."""

    retrieval_utility: float = Field(default=0.0, ge=0.0, le=1.0)
    cross_context_synthesis: float = Field(default=0.0, ge=0.0, le=1.0)
    decision_leverage: float = Field(default=0.0, ge=0.0, le=1.0)
    token_density: float = Field(default=0.0, ge=0.0, le=1.0)
    epistemic_reliability: float = Field(default=0.0, ge=0.0, le=1.0)
    recency_reinforcement: float = Field(default=0.0, ge=0.0, le=1.0)
    graph_centrality: float = Field(default=0.0, ge=0.0, le=1.0)
    composite_score: float = Field(default=0.0, ge=0.0, le=1.0)
    tier: KnowledgeTier = KnowledgeTier.EPHEMERAL


class KnowledgeNode(BaseModel):
    """
    Kanonisk kunskapsenhet (kort) som växer i precision och värde över tid.

    Innehållet är en lista påståenden med källhändelser. ``summary``, ``facts`` och
    ``open_questions`` är vyer över påståendena och lagras aldrig för sig.
    """

    node_id: str
    canonical_key: str
    title: str
    node_type: NodeType
    claims: List[Claim] = Field(default_factory=list)
    sources_seen: List[str] = Field(default_factory=list)
    sessions_seen: List[str] = Field(default_factory=list)

    verification_status: VerificationStatus = VerificationStatus.OBSERVED
    occurrence_count: int = Field(default=1, ge=1)
    decision_mentions: int = Field(default=0, ge=0)
    retrieval_hits: int = Field(default=0, ge=0)
    helpful_votes: int = Field(default=0, ge=0)
    unhelpful_votes: int = Field(default=0, ge=0)

    first_seen: datetime = Field(default_factory=utc_now)
    last_seen: datetime = Field(default_factory=utc_now)
    usefulness: UsefulnessBreakdown = Field(default_factory=UsefulnessBreakdown)
    is_evergreen: bool = False
    # (claim_id, event_id) som ska läggas till påståenden vars källor inte är inlästa.
    _pending_sources: List[Tuple[str, str]] = PrivateAttr(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def summary(self) -> str:
        """Första iakttagelsen av ämnet; saknas en sådan, kortets första påstående."""
        for claim in self.claims:
            if claim.kind == ClaimKind.SEEN:
                return claim.text
        for claim in self.claims:
            if claim.kind not in (ClaimKind.URL, ClaimKind.TAG):
                return claim.text
        return ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def facts(self) -> List[str]:
        return [
            f"[{c.kind.value}] {c.text}"
            for c in self.claims
            if c.kind not in _NON_FACT_KINDS
        ]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def open_questions(self) -> List[str]:
        return [c.text for c in self.claims if c.kind == ClaimKind.QUESTION]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def related_urls(self) -> List[str]:
        """Ett repos kanoniska adress följer av dess namn; övriga adresser är påståenden med källa."""
        urls: List[str] = []
        if self.node_type == NodeType.REPOSITORY:
            # "ägare/repo" ligger på GitHub; ett namn som börjar med en värd ("gitlab.com/ägare/repo") bär sin egen.
            host_first = "." in self.title.split("/", 1)[0]
            urls.append(f"https://{self.title}" if host_first else f"https://github.com/{self.title}")
        for claim in self.claims:
            if claim.kind == ClaimKind.URL and claim.text not in urls:
                urls.append(claim.text)
        return urls

    @computed_field  # type: ignore[prop-decorator]
    @property
    def tags(self) -> List[str]:
        return [c.text for c in self.claims if c.kind == ClaimKind.TAG]

    def add_claim(
        self,
        kind: ClaimKind,
        text: str,
        status: VerificationStatus,
        event_id: str,
        created_at: Optional[datetime] = None,
    ) -> Claim:
        """
        Lägg ett påstående på kortet. Samma slag och text ger en ny källa på det befintliga
        påståendet i stället för en dubblett, och den starkaste statusen vinner.
        """
        text = text.strip()
        for claim in self.claims:
            if claim.kind == kind and claim.text == text:
                if not claim._sources_known:
                    self._pending_sources.append((claim.claim_id, event_id))
                elif event_id not in claim.source_event_ids:
                    claim.source_event_ids.append(event_id)
                    del claim.source_event_ids[:-MAX_SOURCES_PER_CLAIM]
                if _STATUS_RANK[status] > _STATUS_RANK[claim.status]:
                    claim.status = status
                return claim

        claim = Claim(
            kind=kind,
            text=text,
            status=status,
            created_at=created_at or utc_now(),
            source_event_ids=[event_id],
        )
        self.claims.append(claim)

        cap = CLAIM_CAPS.get(kind)
        if cap:
            same = [c for c in self.claims if c.kind == kind]
            if len(same) > cap:
                # Behåll den första (kortets ursprungliga iakttagelse) och de senaste.
                dropped = {c.claim_id for c in same[1 : len(same) - cap + 1]}
                self.claims = [c for c in self.claims if c.claim_id not in dropped]
        return claim


class KnowledgeEdge(BaseModel):
    """Riktad eller kanonisk relation mellan två kunskapsnoder."""

    edge_id: str = Field(default_factory=lambda: f"edge_{uuid.uuid4().hex[:10]}")
    source_node_id: str
    target_node_id: str
    relation: str
    weight: float = Field(default=1.0, ge=0.0)
    evidence_event_ids: List[str] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=utc_now)


class CommunicationDebtRecord(BaseModel):
    """Dokumenterad kommunikationsskuld med förutsägbar dom (PASS / WARN / BLOCK)."""

    debt_id: str = Field(default_factory=lambda: f"debt_{uuid.uuid4().hex[:10]}")
    created_at: datetime = Field(default_factory=utc_now)
    workspace: str = "global"
    source_actor: str
    target_actor: str
    artifact_ref: str
    artifact_estimated_lines: int = Field(default=0, ge=0)
    expected_read_coverage: float = Field(default=0.15, ge=0.0, le=1.0)
    estimated_unread_lines: int = Field(default=0, ge=0)
    implicit_assumptions: List[str] = Field(default_factory=list)
    unanchored_references: List[str] = Field(default_factory=list)
    missing_dod_dimensions: List[str] = Field(default_factory=list)
    debt_score: float = Field(default=0.0, ge=0.0, le=1.0)
    verdict: Literal["PASS", "WARN", "BLOCK"] = "PASS"
    risk_reasons: List[str] = Field(default_factory=list)
    required_fixes: List[str] = Field(default_factory=list)
    resolved: bool = False
    # Händelsen skulden härleddes ur, om den kom via intaget. Rensas händelsen följer skulden med.
    source_event_id: Optional[str] = None


class HandoffContract(BaseModel):
    """Självbärande överlämningskontrakt som betalar av kommunikationsskuld före exekvering."""

    contract_id: str = Field(default_factory=lambda: f"hnd_{uuid.uuid4().hex[:10]}")
    workspace: str
    target_actor: str
    domain_outcome_dod: List[str]
    explicit_non_negotiables: List[str]
    self_contained_context: str
    verification_gate_questions: List[str]
    resolved_debt_ids: List[str] = Field(default_factory=list)

    def render_markdown(self) -> str:
        lines = [
            f"# Självbärande Handoff-kontrakt ({self.contract_id})",
            f"- **Arbetsyta:** `{self.workspace}` | **Mottagare:** `{self.target_actor}`",
            "- **Grundregel:** Mottagaren har NOLL delat kontextminne. Inget är underförstått.",
            "\n## 1. Observerbar Definition of Done (utfall i domäntermer)",
        ]
        lines.extend(f"- [ ] {item}" for item in self.domain_outcome_dod)
        lines.append("\n## 2. Explicita spärrar & krav")
        lines.extend(f"- {item}" for item in self.explicit_non_negotiables)
        lines.append("\n## 3. Självbärande kontext (inga externa 'se README'-antaganden)")
        lines.append(self.self_contained_context)
        lines.append("\n## 4. Verifieringsgrind (måste besvaras med konkreta citat FÖRE implementation)")
        lines.extend(f"{i}. {q}" for i, q in enumerate(self.verification_gate_questions, start=1))
        return "\n".join(lines)


class ContextSection(BaseModel):
    """Tokenmätt sektion i ett monterat kontextpaket."""

    section_id: str
    title: str
    content: str
    priority: int = Field(default=50, ge=0, le=100)
    estimated_tokens: int = 0
    included_ids: List[str] = Field(default_factory=list)


class ContextPacket(BaseModel):
    """Förutsägbart, tokenbudgeterat kontextpaket från ett användningssätt (Mode)."""

    packet_id: str = Field(default_factory=lambda: f"pkt_{uuid.uuid4().hex[:10]}")
    mode_name: str
    query: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    token_budget: int
    estimated_tokens: int
    system_directives: List[str] = Field(default_factory=list)
    sections: List[ContextSection] = Field(default_factory=list)
    included_node_ids: List[str] = Field(default_factory=list)
    included_episode_ids: List[str] = Field(default_factory=list)
    omitted_sections: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    def render_prompt(self) -> str:
        parts: List[str] = [
            f"<context_packet mode=\"{self.mode_name}\" tokens=\"{self.estimated_tokens}/{self.token_budget}\">"
        ]
        if self.system_directives:
            parts.append("## Direktiver")
            parts.extend(f"- {d}" for d in self.system_directives)
        for sec in self.sections:
            parts.append(f"\n## {sec.title}\n{sec.content}")
        if self.query:
            parts.append(f"\n## Användarens fråga / fokus\n{self.query}")
        parts.append("</context_packet>")
        return "\n".join(parts)
