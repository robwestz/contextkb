# -*- coding: utf-8 -*-
"""
Användbarhetsmotor (UsefulnessScorer) + ren Python-PageRank.

Definierar operationellt vad "användbar" betyder så att en aktivitetslogg systematiskt
förvandlas till en självförbättrande kunskapsbas med tydliga livscykelnivåer:
    EPHEMERAL (< 0.35) -> ACTIVE (0.35–0.54) -> CANONICAL (0.55–0.71) -> EVERGREEN (>= 0.72)
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from .config import ContextEngineConfig, get_config
from .models import (
    KnowledgeNode,
    KnowledgeTier,
    NodeType,
    UsefulnessBreakdown,
    VerificationStatus,
    utc_now,
)


class GraphCentralityCalculator:
    """Deterministisk, beroendefri viktad PageRank över kunskapsgrafen."""

    @staticmethod
    def compute(
        node_ids: Sequence[str],
        edges: Sequence[Tuple[str, str, float]],
        damping: float = 0.85,
        iterations: int = 20,
    ) -> Dict[str, float]:
        sorted_ids = sorted(set(node_ids))
        n = len(sorted_ids)
        if n == 0:
            return {}
        if n == 1:
            return {sorted_ids[0]: 1.0}

        adj: Dict[str, List[Tuple[str, float]]] = {nid: [] for nid in sorted_ids}
        out_weight: Dict[str, float] = {nid: 0.0 for nid in sorted_ids}
        for src, tgt, w in sorted(edges):
            if src in adj and tgt in adj and src != tgt and w > 0:
                adj[src].append((tgt, w))
                adj[tgt].append((src, w))
                out_weight[src] += w
                out_weight[tgt] += w

        scores: Dict[str, float] = {nid: 1.0 / n for nid in sorted_ids}
        base = (1.0 - damping) / n

        for _ in range(iterations):
            next_scores: Dict[str, float] = {nid: base for nid in sorted_ids}
            dangling = sum(scores[nid] for nid in sorted_ids if out_weight[nid] == 0.0)
            dangling_share = damping * dangling / n
            for nid in sorted_ids:
                next_scores[nid] += dangling_share
                if out_weight[nid] > 0:
                    for nbr, w in adj[nid]:
                        next_scores[nbr] += damping * scores[nid] * (w / out_weight[nid])
            scores = next_scores

        max_val = max(scores.values()) or 1.0
        return {nid: round(val / max_val, 4) for nid, val in scores.items()}


class UsefulnessScorer:
    """
    Transparent, förklaringsbar värderingsfunktion för kunskapsnoder (0.0 – 1.0).

    Sex mätbara dimensioner:
      1. cross_context_synthesis (25%): förekomst över flera appar/sessioner + PageRank
      2. decision_leverage       (22%): koppling till beslut, kloning, fallgropar, DoD
      3. retrieval_utility       (15%): sökbara fakta, URL:er, taggar & tidigare träffar
      4. recency_reinforcement   (15%): adaptiv Ebbinghaus-kurva + feedbackröster
      5. epistemic_reliability   (13%): observerad fakta vs agentpåstående/antagande
      6. token_density           (10%): hög faktatäthet per token
    """

    WEIGHTS: Dict[str, float] = {
        "cross_context_synthesis": 0.25,
        "decision_leverage": 0.22,
        "retrieval_utility": 0.15,
        "recency_reinforcement": 0.15,
        "epistemic_reliability": 0.13,
        "token_density": 0.10,
    }

    RELIABILITY_MAP: Dict[VerificationStatus, float] = {
        VerificationStatus.USER_CONFIRMED: 1.00,
        VerificationStatus.OBSERVED: 0.85,
        VerificationStatus.AGENT_CLAIMED: 0.45,
        VerificationStatus.ASSUMED: 0.25,
        VerificationStatus.SUPERSEDED: 0.10,
    }

    def __init__(self, config: Optional[ContextEngineConfig] = None) -> None:
        self.config = config or get_config()

    def classify_tier(self, composite_score: float) -> KnowledgeTier:
        if composite_score >= self.config.evergreen_threshold:
            return KnowledgeTier.EVERGREEN
        if composite_score >= self.config.canonical_threshold:
            return KnowledgeTier.CANONICAL
        if composite_score >= self.config.active_threshold:
            return KnowledgeTier.ACTIVE
        return KnowledgeTier.EPHEMERAL

    def score(
        self,
        node: KnowledgeNode,
        degree: int = 0,
        centrality: float = 0.0,
        now: Optional[datetime] = None,
    ) -> UsefulnessBreakdown:
        now = now or utc_now()

        # 1. Hittbarhet & struktur
        retrieval = 0.20
        if node.summary:
            retrieval += 0.30
        if node.facts:
            retrieval += min(0.25, len(node.facts) * 0.08)
        if node.related_urls or node.tags:
            retrieval += 0.15
        if node.retrieval_hits > 0:
            retrieval += min(0.10, math.log1p(node.retrieval_hits) * 0.05)
        retrieval = min(1.0, retrieval)

        # 2. Tvärkontextuell syntes
        unique_sources = len(set(node.sources_seen))
        unique_sessions = len(set(node.sessions_seen))
        cross_context = min(
            1.0,
            0.12
            + 0.24 * max(0, unique_sources - 1)
            + 0.18 * max(0, unique_sessions - 1)
            + 0.08 * min(4, degree)
            + 0.22 * min(1.0, centrality),
        )

        # 3. Besluts- & handlingshävstång
        type_bonus = {
            NodeType.DOMAIN_GOAL: 0.50,
            NodeType.DECISION: 0.45,
            NodeType.PITFALL: 0.45,
            NodeType.PROJECT: 0.35,
            NodeType.REPOSITORY: 0.22,
        }.get(node.node_type, 0.14)
        decision = min(
            1.0,
            type_bonus
            + min(0.42, node.decision_mentions * 0.22)
            + (0.12 if node.open_questions else 0.0),
        )

        # 4. Informationsdensitet per token
        total_chars = len(node.summary) + sum(len(f) for f in node.facts)
        if total_chars == 0:
            density = 0.20
        else:
            units = len(node.facts) + (1 if node.summary else 0) + len(node.open_questions)
            density = min(1.0, 0.30 + (units / max(1.0, total_chars / 180.0)) * 0.35)

        # 5. Epistemisk tillförlitlighet
        reliability = self.RELIABILITY_MAP.get(node.verification_status, 0.50)

        # 6. Självförstärkande minneskurva (adaptiv halveringstid)
        age_days = max(0.0, (now - node.last_seen).total_seconds() / 86400.0)
        stability = (
            1.0
            + math.log1p(node.occurrence_count) * 0.8
            + node.helpful_votes * 0.7
            + node.decision_mentions * 0.5
        )
        effective_half_life = self.config.decay_half_life_days * stability
        decay = math.pow(0.5, age_days / max(0.5, effective_half_life))

        vote_delta = (node.helpful_votes - node.unhelpful_votes) * 0.14
        freq_boost = min(0.32, math.log1p(node.occurrence_count) * 0.14)
        recency_reinforcement = max(0.0, min(1.0, decay * 0.65 + freq_boost + vote_delta))

        composite = round(
            min(
                1.0,
                max(
                    0.0,
                    self.WEIGHTS["retrieval_utility"] * retrieval
                    + self.WEIGHTS["cross_context_synthesis"] * cross_context
                    + self.WEIGHTS["decision_leverage"] * decision
                    + self.WEIGHTS["token_density"] * density
                    + self.WEIGHTS["epistemic_reliability"] * reliability
                    + self.WEIGHTS["recency_reinforcement"] * recency_reinforcement,
                ),
            ),
            4,
        )

        return UsefulnessBreakdown(
            retrieval_utility=round(retrieval, 4),
            cross_context_synthesis=round(cross_context, 4),
            decision_leverage=round(decision, 4),
            token_density=round(density, 4),
            epistemic_reliability=round(reliability, 4),
            recency_reinforcement=round(recency_reinforcement, 4),
            graph_centrality=round(centrality, 4),
            composite_score=composite,
            tier=self.classify_tier(composite),
        )

    def explain(self, node: KnowledgeNode) -> str:
        """Returnera en begriplig, exakt förklaring av nodens användbarhetspoäng."""
        u = node.usefulness
        return (
            f"{node.title} [{node.canonical_key}] -> {u.composite_score:.4f} ({u.tier.value.upper()})\n"
            f"  cross_context_synthesis (25%): {u.cross_context_synthesis:.3f} "
            f"(källor={len(set(node.sources_seen))}, sessioner={len(set(node.sessions_seen))}, PageRank={u.graph_centrality:.3f})\n"
            f"  decision_leverage       (22%): {u.decision_leverage:.3f} (beslut/kloner={node.decision_mentions})\n"
            f"  retrieval_utility       (15%): {u.retrieval_utility:.3f} (fakta={len(node.facts)}, träffar={node.retrieval_hits})\n"
            f"  recency_reinforcement   (15%): {u.recency_reinforcement:.3f} (förekomster={node.occurrence_count}, röster=+{node.helpful_votes}/-{node.unhelpful_votes})\n"
            f"  epistemic_reliability   (13%): {u.epistemic_reliability:.3f} (status={node.verification_status.value})\n"
            f"  token_density           (10%): {u.token_density:.3f}"
        )
