# -*- coding: utf-8 -*-
"""
Systematisk Kommunikationsskuld & Vibecoder-DoD Revisor.

Granskar planer, README-överlämningar, promptar och agent-handoffs enligt en fast,
deterministisk poängmatris (0.0 – 1.0) och ger en tydlig dom: PASS / WARN / BLOCK.

Tre systematiska kontrollaxlar:
  1. Lästäckningsrisk (max 0.35): adresserar 10–15 %-regeln för planer/kod skrivna av annan agent.
  2. Implicit kontextläckage (max 0.30): fångar underförstådda referenser & oankrade filpekare.
  3. Utfalls-DoD-kompletthet (max 0.35): kontrollerar observerbart resultat, verifieringskommando,
     avgränsningar/spärrar och domänsyfte.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, Literal, Optional, Sequence

from .config import ContextEngineConfig, get_config
from .models import CommunicationDebtRecord, HandoffContract


class CommunicationDebtAuditor:
    """Deterministisk revisor för user-agent och agent-agent kommunikationsskuld."""

    IMPLICIT_PHRASES = (
        (r"\bse\s+readme\b", "se README"),
        (r"\bread\s+the\s+readme\b", "read the README"),
        (r"\bsom\s+vi\s+pratade\s+om\b", "som vi pratade om"),
        (r"\bsom\s+vanligt\b", "som vanligt"),
        (r"\bfölj\s+planen\b", "följ planen"),
        (r"\bfollow\s+the\s+plan\b", "follow the plan"),
        (r"\buppenbart\b", "uppenbart"),
        (r"\bdu\s+vet\s+vad\s+jag\s+menar\b", "du vet vad jag menar"),
        (r"\bunderförstått\b", "underförstått"),
        (r"\bas\s+discussed\b", "as discussed"),
        (r"\bsee\s+above\b", "see above"),
    )

    EXTERNAL_FILE_REF_RE = re.compile(
        r"\b([A-Za-z0-9_\-./]+?\.(?:md|py|ts|tsx|js|json|yaml|yml|toml|sql))\b",
        re.IGNORECASE,
    )

    # Fyra mätbara DoD-dimensioner
    DOD_CHECKS = {
        "observable_outcome": (
            r"\b(dod|definition\s+of\s+done|acceptanskriteri|ska\s+resultera\s+i|ska\s+returnera|"
            r"expected\s+output|utfall|mätbar|<=|>=|<\s*\d+\s*ms|under\s+\d+\s*(ms|sek))\b"
        ),
        "verification_method": (
            r"\b(verifiera|pytest|unittest|testa\s+genom|curl\b|assert\b|kontrollera\s+att|"
            r"verification|verify\s+by|exit\s+code\s+0|kör\s+kommando)\b"
        ),
        "constraints_non_goals": (
            r"\b(får\s+inte|inte\s+röra|utan\s+att\s+bryta|non-goal|constraint|spärr|begränsning|"
            r"do\s+not\s+modify|must\s+not|behåll\s+bakåtkompatibilitet)\b"
        ),
        "domain_intent": (
            r"\b(syfte|användaren\s+ska\s+kunna|för\s+att\s+uppnå|affärsmål|seo|effekt|arbetsflöde|"
            r"goal:|purpose:|outcome:)\b"
        ),
    }

    def __init__(self, config: Optional[ContextEngineConfig] = None) -> None:
        self.config = config or get_config()

    def audit_text(
        self,
        text: str,
        *,
        workspace: str = "global",
        source_actor: str = "agent:planner",
        target_actor: str = "agent:coder",
        artifact_ref: str = "prompt_handoff",
        artifact_lines: Optional[int] = None,
        written_by_other_agent: bool = True,
        expected_read_coverage: Optional[float] = None,
        has_inline_contracts: bool = False,
    ) -> CommunicationDebtRecord:
        """Granska en överlämningstext deterministiskt och returnera full rapport."""
        lines = artifact_lines if artifact_lines is not None else max(1, len(text.splitlines()))
        read_cov = expected_read_coverage or self.config.assumed_foreign_agent_read_ratio
        unread_lines = int(round(lines * (1.0 - read_cov))) if written_by_other_agent and lines > 30 else 0

        score = 0.0
        reasons: List[str] = []
        fixes: List[str] = []
        implicit_hits: List[str] = []
        unanchored_refs: List[str] = []
        missing_dod: List[str] = []

        # --- Axel 1: Lästäckningsrisk (0.0 – 0.35) ---
        if written_by_other_agent:
            if lines >= 120:
                score += 0.35
                reasons.append(
                    f"Artefakten ({lines} rader) kommer från en annan agent/session — under 15%-regeln "
                    f"läses bara ~{int(read_cov * 100)}% (~{unread_lines} rader riskerar att missas tyst)."
                )
                fixes.append(
                    "Dela upp överlämningen i atomära delsteg (< 60 rader) med tvingande citat-verifiering per steg."
                )
            elif lines >= 60:
                score += 0.20
                reasons.append(
                    f"Medellång artefakt ({lines} rader) från annan agent — risk för partiell läsning (~{unread_lines} olästa rader)."
                )
                fixes.append("Lägg till en 3-punkts sammanfattning av icke-förhandlingsbara krav överst.")

        # --- Axel 2: Implicit kontextläckage (0.0 – 0.30) ---
        for pattern, label in self.IMPLICIT_PHRASES:
            if re.search(pattern, text, re.IGNORECASE):
                implicit_hits.append(label)

        if implicit_hits:
            score += min(0.22, 0.11 * len(implicit_hits))
            reasons.append(
                f"Innehåller {len(implicit_hits)} underförstådda referenser ({', '.join(implicit_hits)}) "
                "som blir meningslösa utan avsändarens kontextminne."
            )
            fixes.append("Ersätt varje implicit referens med explicit inbäddad fakta eller exakt kontrakt.")

        if not has_inline_contracts:
            file_refs = sorted(set(self.EXTERNAL_FILE_REF_RE.findall(text)))
            # Ignorera om det bara är själva artefaktens namn och texten innehåller kodblock
            has_code_blocks = "```" in text
            if file_refs and not has_code_blocks:
                unanchored_refs = file_refs[:8]
                score += 0.08
                reasons.append(
                    f"Pekar på externa filer ({', '.join(unanchored_refs[:4])}) utan inbäddat gränssnitt/kontrakt."
                )
                fixes.append("Klistra in relevanta signaturer/scheman direkt i handoff-kontraktet.")

        # --- Axel 3: Utfalls-DoD-kompletthet (0.0 – 0.35) ---
        dod_weights = {
            "observable_outcome": 0.14,
            "verification_method": 0.09,
            "constraints_non_goals": 0.06,
            "domain_intent": 0.06,
        }
        dod_labels = {
            "observable_outcome": "Mätbart utfall / acceptanskriterium (vad som konkret ska fungera vid DoD)",
            "verification_method": "Verifieringsmetod (exakt kommando, test eller observerbar kontroll)",
            "constraints_non_goals": "Spärrar & avgränsningar (vad som INTE får ändras eller brytas)",
            "domain_intent": "Domänsyfte (varför / vilken domäneffekt användaren vill uppnå)",
        }
        for dim, pattern in self.DOD_CHECKS.items():
            if not re.search(pattern, text, re.IGNORECASE):
                score += dod_weights[dim]
                missing_dod.append(dod_labels[dim])

        if missing_dod:
            reasons.append(f"Saknar {len(missing_dod)}/4 DoD-dimensioner — hög risk för falskt samförstånd.")
            fixes.append("Komplettera DoD i domäntermer innan någon kod skrivs.")

        final_score = round(min(1.0, score), 3)
        verdict: Literal["PASS", "WARN", "BLOCK"]
        if final_score >= self.config.debt_block_threshold:
            verdict = "BLOCK"
        elif final_score >= self.config.debt_warn_threshold:
            verdict = "WARN"
        else:
            verdict = "PASS"

        return CommunicationDebtRecord(
            workspace=workspace,
            source_actor=source_actor,
            target_actor=target_actor,
            artifact_ref=artifact_ref,
            artifact_estimated_lines=lines,
            expected_read_coverage=read_cov,
            estimated_unread_lines=unread_lines,
            implicit_assumptions=implicit_hits,
            unanchored_references=unanchored_refs,
            missing_dod_dimensions=missing_dod,
            debt_score=final_score,
            verdict=verdict,
            risk_reasons=reasons,
            required_fixes=fixes,
        )

    def audit_file(
        self,
        file_path: str | Path,
        *,
        workspace: str = "global",
        source_actor: str = "agent:planner",
        target_actor: str = "agent:coder",
        written_by_other_agent: bool = True,
    ) -> CommunicationDebtRecord:
        """Granska en faktisk plan-, prompt- eller README-fil på disk."""
        p = Path(file_path)
        text = p.read_text(encoding="utf-8")
        return self.audit_text(
            text,
            workspace=workspace,
            source_actor=source_actor,
            target_actor=target_actor,
            artifact_ref=str(p),
            artifact_lines=len(text.splitlines()),
            written_by_other_agent=written_by_other_agent,
        )

    @staticmethod
    def compile_handoff_contract(
        *,
        workspace: str,
        target_actor: str,
        domain_outcome_dod: Sequence[str],
        self_contained_context: str,
        debts: Sequence[CommunicationDebtRecord] = (),
        explicit_non_negotiables: Sequence[str] = (),
    ) -> HandoffContract:
        """Bygg ett självbärande handoff-kontrakt som tvingar fram bevisad lästäckning."""
        gate_questions = [
            "Återge varje DoD-utfall med egna ord och ange exakt hur du kommer verifiera det.",
            "Lista samtliga filer som skapas/ändras samt vilka kontrakt som INTE får brytas.",
        ]
        for d in debts:
            if d.implicit_assumptions:
                gate_questions.append(
                    f"För `{d.artifact_ref}`: hur ersätter du de tidigare implicita referenserna "
                    f"({', '.join(d.implicit_assumptions)}) utan att gissa?"
                )
            if d.estimated_unread_lines > 0:
                gate_questions.append(
                    f"Artefakten `{d.artifact_ref}` är {d.artifact_estimated_lines} rader — citera exakt de 3 "
                    "viktigaste tekniska kraven från andra halvan av dokumentet innan du skriver kod."
                )

        non_neg = list(explicit_non_negotiables) or [
            "Anta 0 % delat kontextminne — fråga direkt om något domänkrav är tvetydigt.",
            "Skriv ingen kod förrän verifieringsgrinden nedan är besvarad och godkänd.",
        ]
        return HandoffContract(
            workspace=workspace,
            target_actor=target_actor,
            domain_outcome_dod=list(domain_outcome_dod),
            explicit_non_negotiables=non_neg,
            self_contained_context=self_contained_context,
            verification_gate_questions=gate_questions,
            resolved_debt_ids=[d.debt_id for d in debts],
        )
