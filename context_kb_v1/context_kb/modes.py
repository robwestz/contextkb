# -*- coding: utf-8 -*-
"""
Komponerbara kontextblock och snabbmonterade användningssätt (Modes).

Stöder både programmatisk komposition och deklarativa JSON-definitioner så att
nya användningssätt kan skapas och förutsägbart monteras inom hård tokenbudget.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .config import get_config
from .contracts import ContextBlockProtocol
from .models import ContextPacket, ContextSection, NodeType, estimate_tokens
from .store import SQLiteContextKnowledgeStore


class PresentWindowBlock:
    """Hämtar ENBART det rullande presens-fönstret (rubricerade episoder)."""

    def __init__(self, minutes: Optional[int] = None, priority: int = 10) -> None:
        self.block_id = "present_window"
        self.minutes = minutes
        self.priority = priority

    def build(
        self,
        store: SQLiteContextKnowledgeStore,
        query: str,
        params: Dict[str, Any],
    ) -> Optional[ContextSection]:
        window = int(params.get("window_minutes", self.minutes or get_config().present_window_minutes))
        episodes = store.get_recent_episodes(
            minutes=window,
            session_id=params.get("session_id"),
            reference_time=params.get("reference_time"),
        )
        if not episodes:
            return None
        rendered = "\n\n".join(ep.compact_summary for ep in episodes)
        return ContextSection(
            section_id=self.block_id,
            title=f"Presens-kontext (senaste {window} min, rubricerad)",
            content=rendered,
            priority=self.priority,
            estimated_tokens=estimate_tokens(rendered),
            included_ids=[ep.episode_id for ep in episodes],
        )


class RelevantKnowledgeBlock:
    """Hämtar högst rankade kunskapsnoder via FTS5 + entitetsberikning från nuets episod."""

    def __init__(
        self,
        limit: int = 6,
        min_usefulness: float = 0.25,
        node_types: Optional[List[NodeType]] = None,
        priority: int = 20,
        title: str = "Relevant destillerad kunskap (Knowledge Base)",
    ) -> None:
        self.block_id = f"kb_{re.sub(r'[^a-z0-9]+', '_', title.lower())[:22]}"
        self.limit = limit
        self.min_usefulness = min_usefulness
        self.node_types = node_types
        self.priority = priority
        self.title = title

    def build(
        self,
        store: SQLiteContextKnowledgeStore,
        query: str,
        params: Dict[str, Any],
    ) -> Optional[ContextSection]:
        terms = [query]
        recent = store.get_recent_episodes(
            minutes=int(params.get("window_minutes", 30)),
            session_id=params.get("session_id"),
            reference_time=params.get("reference_time"),
        )
        for ep in recent[-2:]:
            terms.extend(ep.entities[:4])
        combined = " ".join(filter(None, terms))

        nodes = store.search_nodes(
            combined,
            limit=int(params.get("kb_limit", self.limit)),
            min_usefulness=self.min_usefulness,
            node_types=self.node_types,
        )
        if not nodes:
            return None

        store.bump_retrieval_hits([n.node_id for n in nodes])
        lines: List[str] = []
        for n in nodes:
            facts_str = "; ".join(n.facts[-2:]) if n.facts else n.summary
            lines.append(
                f"- **{n.title}** (`{n.node_type.value}`, {n.usefulness.tier.value.upper()} "
                f"{n.usefulness.composite_score:.2f}, källor: {','.join(n.sources_seen[:4])}, "
                f"status: {n.verification_status.value}): {facts_str}"
            )
            if n.related_urls:
                lines.append(f"  - URL: {n.related_urls[0]}")

        rendered = "\n".join(lines)
        return ContextSection(
            section_id=self.block_id,
            title=self.title,
            content=rendered,
            priority=self.priority,
            estimated_tokens=estimate_tokens(rendered),
            included_ids=[n.node_id for n in nodes],
        )


class GraphNeighborhoodBlock:
    """Traverserar kunskapsgrafen 1 hopp ut för tvärkontextuella samband."""

    def __init__(self, priority: int = 35, max_seeds: int = 3) -> None:
        self.block_id = "graph_neighborhood"
        self.priority = priority
        self.max_seeds = max_seeds

    def build(
        self,
        store: SQLiteContextKnowledgeStore,
        query: str,
        params: Dict[str, Any],
    ) -> Optional[ContextSection]:
        seeds = store.search_nodes(query, limit=self.max_seeds)
        if not seeds:
            return None

        lines: List[str] = []
        included: List[str] = []
        for seed in seeds:
            neighbors = store.get_neighbors(seed.node_id, limit=4)
            if not neighbors:
                continue
            rel_str = " | ".join(f"{rel} → {nbr.title} (vikt {w:.1f})" for rel, nbr, w in neighbors)
            lines.append(f"- **{seed.title}**: {rel_str}")
            included.append(seed.node_id)
            included.extend(nbr.node_id for _, nbr, _ in neighbors)

        if not lines:
            return None
        rendered = "\n".join(lines)
        return ContextSection(
            section_id=self.block_id,
            title="Tvärkontextuella samband (Kunskapsgraf)",
            content=rendered,
            priority=self.priority,
            estimated_tokens=estimate_tokens(rendered),
            included_ids=list(dict.fromkeys(included)),
        )


class CommunicationDebtBlock:
    """Injekterar aktiva kommunikationsskulder & blockerande handoff-risker."""

    def __init__(self, priority: int = 15, limit: int = 5) -> None:
        self.block_id = "communication_debt"
        self.priority = priority
        self.limit = limit

    def build(
        self,
        store: SQLiteContextKnowledgeStore,
        query: str,
        params: Dict[str, Any],
    ) -> Optional[ContextSection]:
        debts = store.get_open_comm_debt(workspace=params.get("workspace"), limit=self.limit)
        if not debts:
            return None

        lines: List[str] = []
        for d in debts:
            lines.append(
                f"- **[{d.verdict} | {d.debt_score:.2f}]** `{d.artifact_ref}` ({d.source_actor} → {d.target_actor}, "
                f"lästäckning ~{int(d.expected_read_coverage * 100)}%, ~{d.estimated_unread_lines} olästa rader)"
            )
            for reason in d.risk_reasons[:3]:
                lines.append(f"  - Risk: {reason}")
            if d.implicit_assumptions:
                lines.append(f"  - Implicita antaganden: {', '.join(d.implicit_assumptions)}")
            if d.missing_dod_dimensions:
                lines.append(f"  - Saknad DoD: {'; '.join(d.missing_dod_dimensions)}")

        rendered = "\n".join(lines)
        return ContextSection(
            section_id=self.block_id,
            title="Aktiv Kommunikationsskuld & Handoff-risker",
            content=rendered,
            priority=self.priority,
            estimated_tokens=estimate_tokens(rendered),
            included_ids=[d.debt_id for d in debts],
        )


class ComposableContextMode:
    """
    Deterministisk lägesmonterare: sätter ihop prioriterade block + systemdirektiv
    inom en hård tokenbudget utan överraskningar.
    """

    def __init__(
        self,
        name: str,
        description: str,
        blocks: Sequence[ContextBlockProtocol],
        system_directives: Sequence[str],
        default_token_budget: Optional[int] = None,
    ) -> None:
        self.name = name
        self.description = description
        self.blocks = list(blocks)
        self.system_directives = list(system_directives)
        self.default_token_budget = default_token_budget

    def assemble(
        self,
        store: SQLiteContextKnowledgeStore,
        query: str = "",
        token_budget: Optional[int] = None,
        **params: Any,
    ) -> ContextPacket:
        cfg = get_config()
        budget = token_budget or self.default_token_budget or cfg.default_token_budget
        used = sum(estimate_tokens(d, cfg.chars_per_token_estimate) for d in self.system_directives)
        used += estimate_tokens(query, cfg.chars_per_token_estimate)

        ordered_blocks = sorted(self.blocks, key=lambda b: (b.priority, b.block_id))
        built = [sec for b in ordered_blocks if (sec := b.build(store, query, params)) is not None]

        kept: List[ContextSection] = []
        omitted: List[str] = []
        node_ids: List[str] = []
        ep_ids: List[str] = []

        for sec in built:
            if used + sec.estimated_tokens <= budget:
                kept.append(sec)
                used += sec.estimated_tokens
                for iid in sec.included_ids:
                    if iid.startswith("node_"):
                        node_ids.append(iid)
                    elif iid.startswith("ep_"):
                        ep_ids.append(iid)
            else:
                remaining = budget - used
                if remaining >= 100:
                    max_chars = max(40, int(remaining * cfg.chars_per_token_estimate) - 35)
                    trimmed = sec.content[:max_chars].rstrip() + "\n... [trimmat för tokenbudget]"
                    t_sec = sec.model_copy(
                        update={
                            "content": trimmed,
                            "estimated_tokens": estimate_tokens(trimmed, cfg.chars_per_token_estimate),
                        }
                    )
                    kept.append(t_sec)
                    used += t_sec.estimated_tokens
                else:
                    omitted.append(sec.section_id)

        return ContextPacket(
            mode_name=self.name,
            query=query,
            token_budget=budget,
            estimated_tokens=used,
            system_directives=list(self.system_directives),
            sections=kept,
            included_node_ids=list(dict.fromkeys(node_ids)),
            included_episode_ids=list(dict.fromkeys(ep_ids)),
            omitted_sections=omitted,
            metadata={"description": self.description},
        )


def build_block_from_spec(spec: Dict[str, Any]) -> ContextBlockProtocol:
    """Fabriksfunktion för deklarativa JSON-definierade lägen."""
    btype = spec["type"]
    priority = int(spec.get("priority", 20))
    if btype == "present_window":
        return PresentWindowBlock(minutes=spec.get("minutes"), priority=priority)
    if btype == "relevant_knowledge":
        raw_types = spec.get("node_types")
        ntypes = [NodeType(t) for t in raw_types] if raw_types else None
        return RelevantKnowledgeBlock(
            limit=int(spec.get("limit", 6)),
            min_usefulness=float(spec.get("min_usefulness", 0.25)),
            node_types=ntypes,
            priority=priority,
            title=spec.get("title", "Relevant destillerad kunskap (Knowledge Base)"),
        )
    if btype == "graph_neighborhood":
        return GraphNeighborhoodBlock(priority=priority, max_seeds=int(spec.get("max_seeds", 3)))
    if btype == "communication_debt":
        return CommunicationDebtBlock(priority=priority, limit=int(spec.get("limit", 5)))
    raise ValueError(f"Okänd blocktyp: {btype!r}")


def load_modes_from_json(path: str | Path) -> List[ComposableContextMode]:
    """Ladda extra användningssätt deklarativt från en JSON-fil."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    modes: List[ComposableContextMode] = []
    for entry in raw.get("modes", []):
        blocks = [build_block_from_spec(b) for b in entry.get("blocks", [])]
        modes.append(
            ComposableContextMode(
                name=entry["name"],
                description=entry.get("description", ""),
                blocks=blocks,
                system_directives=entry.get("directives", []),
                default_token_budget=entry.get("token_budget"),
            )
        )
    return modes


def build_default_modes() -> List[ComposableContextMode]:
    """Sex produktionsklara standardlägen."""
    anti_sycophancy = (
        "ANTI-SYKOFANTI: Svara rakt, sakligt och kritiskt prövande. Inget smicker, inga tomma "
        "bekräftelser och upprepa aldrig kontext som redan finns i paketet."
    )

    return [
        ComposableContextMode(
            name="present_quick_ask",
            description="Snabbchatt för nuet: rullande rubricerad presens-kontext + berörda KB-noder. Ersätter Google AI Overviews utan sykofanti.",
            blocks=[
                PresentWindowBlock(minutes=25, priority=10),
                RelevantKnowledgeBlock(limit=4, min_usefulness=0.20, priority=20),
            ],
            system_directives=[
                anti_sycophancy,
                "ROLL: Snabb sidokamrat i realtid (optimerad för t.ex. Claude Haiku / Gemini Flash). Utgå direkt från presens-kontexten.",
                "FORMAT: Kort, konkret och handlingsinriktat.",
            ],
            default_token_budget=1100,
        ),
        ComposableContextMode(
            name="ide_meta_advisor",
            description="Rådgivare en nivå ovanför IDE-agenterna: skriver inte kod, väger beslut, fallgropar och grafkopplingar inför prompting.",
            blocks=[
                PresentWindowBlock(minutes=30, priority=10),
                RelevantKnowledgeBlock(
                    limit=6,
                    min_usefulness=0.28,
                    node_types=[NodeType.PROJECT, NodeType.REPOSITORY, NodeType.DECISION, NodeType.PITFALL],
                    priority=20,
                    title="Projektbeslut, repon & kända fallgropar",
                ),
                GraphNeighborhoodBlock(priority=30),
            ],
            system_directives=[
                anti_sycophancy,
                "ROLL: Strategisk meta-rådgivare ovanför IDE:n. Du skriver INTE kod direkt — kodagenterna i IDE:n implementerar.",
                "UPPGIFT: Hjälp användaren fatta kloka arkitektur- och verktygsbeslut och formulera skarpa instruktioner till kodagenten.",
            ],
            default_token_budget=1800,
        ),
        ComposableContextMode(
            name="vibecoder_dod_architect",
            description="Samarbetsläge för domänexpert/vibecoder: spikar mätbar Definition of Done i domäntermer innan någon kod skapas.",
            blocks=[
                PresentWindowBlock(minutes=20, priority=10),
                RelevantKnowledgeBlock(
                    limit=6,
                    min_usefulness=0.20,
                    node_types=[NodeType.DOMAIN_GOAL, NodeType.DECISION, NodeType.PROJECT, NodeType.REPOSITORY],
                    priority=20,
                    title="Domänmål & tidigare produktbeslut",
                ),
                CommunicationDebtBlock(priority=25),
            ],
            system_directives=[
                anti_sycophancy,
                "ANVÄNDARPROFIL: Användaren skriver inte koden själv utan styr med hög systemförståelse och djup domänexpertis (t.ex. SEO, affärseffekt, arbetsflöden).",
                "PROTOMETOD: Innan kod skapas måste du säkerställa en mätbar, observerbar Definition of Done (DoD) uttryckt i användarens domäntermer.",
                "SPÄRR: Anta aldrig att samförstånd om en plan betyder samförstånd om slutresultatet. Ställ 2–4 skarpa klargörande frågor vid minsta lucka.",
            ],
            default_token_budget=1800,
        ),
        ComposableContextMode(
            name="comm_debt_auditor",
            description="Kontrollfunktion mot agent-agent och user-agent kommunikationsskuld (10–15 % lästäckning, dolda README-referenser, saknad DoD).",
            blocks=[
                CommunicationDebtBlock(priority=10, limit=8),
                PresentWindowBlock(minutes=30, priority=20),
                RelevantKnowledgeBlock(
                    limit=5,
                    min_usefulness=0.25,
                    node_types=[NodeType.DECISION, NodeType.PITFALL, NodeType.PROJECT, NodeType.DOMAIN_GOAL],
                    priority=30,
                    title="Beslut & fallgropar som inte får tappas i överlämningen",
                ),
            ],
            system_directives=[
                anti_sycophancy,
                "GRUNDFAKTUM: Mottagande agenter läser i regel bara 10–15 % av planer/kod de inte skrivit själva och vet inte vad de missat.",
                "UPPGIFT: 1) Exponera implicita referenser. 2) Kräv 100 % självbärande handoff-kontrakt. 3) Definiera en verifieringsgrind före kodskrivning.",
            ],
            default_token_budget=1900,
        ),
        ComposableContextMode(
            name="prompt_compiler",
            description="Kompilerar presens-kontext + beslut + fallgropar + DoD till en kopieringsklar, självbärande prompt för en IDE-agent.",
            blocks=[
                PresentWindowBlock(minutes=20, priority=10),
                RelevantKnowledgeBlock(
                    limit=5,
                    min_usefulness=0.25,
                    node_types=[NodeType.DOMAIN_GOAL, NodeType.DECISION, NodeType.REPOSITORY, NodeType.PITFALL],
                    priority=15,
                    title="Fakta, beslut & fallgropar att baka in explicit",
                ),
                CommunicationDebtBlock(priority=25, limit=3),
            ],
            system_directives=[
                anti_sycophancy,
                "UPPGIFT: Skriv en 100 % självbärande prompt att klistra direkt in i IDE-agenten.",
                "KRAV: Noll underförstådda referenser. Inkludera mål, exakta referenser, kända fallgropar samt mätbar DoD + verifieringssteg.",
            ],
            default_token_budget=1600,
        ),
        ComposableContextMode(
            name="deep_research_synthesizer",
            description="Syntetiserar kunskap över flera sessioner via kunskapsgrafen för att koppla utforskade repon och verktyg till dina projekt.",
            blocks=[
                RelevantKnowledgeBlock(limit=10, min_usefulness=0.30, priority=10, title="Högvärdiga kunskapsnoder"),
                GraphNeighborhoodBlock(priority=20, max_seeds=5),
                PresentWindowBlock(minutes=45, priority=30),
            ],
            system_directives=[
                anti_sycophancy,
                "ROLL: Forsknings- och syntesmotor över användarens ackumulerade kunskapsgraf.",
                "UPPGIFT: Koppla historiskt utforskade repon/verktyg med nuvarande fråga. Skilj strikt på observerad fakta och hypoteser.",
            ],
            default_token_budget=2400,
        ),
    ]
