# -*- coding: utf-8 -*-
"""
ContextEngine — sammanhållen huvudfasad för hela kontextdatabasen och kunskapsbasen.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .comm_debt import CommunicationDebtAuditor
from .config import ContextEngineConfig, get_config
from .contracts import CollectorProtocol, ContextBlockProtocol, KnowledgeStoreProtocol
from .memory_files import MemoryFileManager
from .models import (
    AUTO_SESSION_IDS,
    CommunicationDebtRecord,
    ContextPacket,
    ContextSourceType,
    EventKind,
    HandoffContract,
    KnowledgeNode,
    RawContextEvent,
    VerificationStatus,
    utc_now,
)
from .modes import ComposableContextMode, build_default_modes, load_modes_from_json
from .pipeline import (
    CommunicationDebtDetectorStep,
    ContextPipeline,
    DeduplicateStep,
    EntityAndSignalExtractionStep,
    EpisodeSegmentationStep,
    GateStep,
    IngestPipelineContext,
    IngestPipelineResult,
    KnowledgeDistillationStep,
    PersistEventStep,
)
from .policy import CapturePolicy, CaptureRule
from .registry import ContextServiceRegistry
from .store import SQLiteContextKnowledgeStore
from .usefulness import GraphCentralityCalculator, UsefulnessScorer


from .collectors import normalize_git_url


class CollectorMemory:
    """En insamlares minne mellan starter, lagrat genom motorn."""

    def __init__(self, engine: "ContextEngine", collector: str) -> None:
        self._engine = engine
        self._collector = collector

    def get(self, key: str) -> Optional[str]:
        with self._engine.lock:
            return self._engine.store.get_collector_state(self._collector, key)

    def set_many(self, values: Dict[str, str]) -> None:
        with self._engine.lock:
            self._engine.store.set_collector_state(self._collector, values)


class ContextEngine:
    """Fasad som knyter ihop lagring, policy, pipeline, användbarhetsmotor, comm-debt och lägen."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        memory_dir: Optional[str] = None,
        config: Optional[ContextEngineConfig] = None,
        policy: Optional[CapturePolicy] = None,
        siex_extractor: Optional[Any] = None,
    ) -> None:
        self.config = config or get_config()
        # Ett lås för allt som rör motorn. HTTP-servern och watch-loopen delar det.
        self.lock = threading.RLock()
        self._api_token: Optional[str] = None
        self._policy_stamp: Optional[str] = None
        self._session: Optional[tuple] = None
        self._last_extension_event: Optional[float] = None
        self.last_purge_report: Dict[str, int] = {}
        resolved_db = db_path if db_path is not None else self.config.resolved_db_path()
        resolved_mem = memory_dir if memory_dir is not None else (
            None if resolved_db == ":memory:" else self.config.resolved_memory_dir()
        )

        self.store = SQLiteContextKnowledgeStore(db_path=resolved_db)
        self.scorer = UsefulnessScorer(config=self.config)
        self.auditor = CommunicationDebtAuditor(config=self.config)
        self.memory_files = MemoryFileManager(
            memory_dir=resolved_mem,
            max_shard_tokens=self.config.max_shard_tokens,
        )

        stored_policy = self.store.load_policy()
        self.policy = policy or stored_policy or CapturePolicy.default_policy(
            drop_incognito=self.config.drop_incognito_by_default
        )
        self.policy.upgrade_defaults()
        self._save_policy()

        # Grinden står först: inget steg läser eller skriver lagret före policy och maskering.
        self.pipeline = (
            ContextPipeline("context-kb-v1")
            .add_step(GateStep())
            .add_step(DeduplicateStep())
            .add_step(PersistEventStep())
            .add_step(EntityAndSignalExtractionStep(siex_extractor=siex_extractor))
            .add_step(EpisodeSegmentationStep())
            .add_step(KnowledgeDistillationStep())
            .add_step(CommunicationDebtDetectorStep())
        )

        self.registry = ContextServiceRegistry()
        self.registry.register_component(KnowledgeStoreProtocol, "SQLiteContextKnowledgeStore", self.store)
        for mode in build_default_modes():
            self.registry.register_mode(mode)
        if self.config.custom_modes_path and Path(self.config.custom_modes_path).exists():
            self.load_modes_file(self.config.custom_modes_path)

    # -- Policy / UI-styrning --

    def add_capture_rule(self, rule: CaptureRule) -> None:
        """Lägg till eller ersätt en regel. Kastar ValueError om ett mönster inte går att kompilera."""
        self.policy.upsert_rule(rule)
        self._save_policy()

    def remove_capture_rule(self, rule_id: str) -> bool:
        removed = self.policy.remove_rule(rule_id)
        if removed:
            self._save_policy()
        return removed

    def toggle_capture_rule(self, rule_id: str, enabled: bool) -> bool:
        changed = self.policy.set_rule_enabled(rule_id, enabled)
        if changed:
            self._save_policy()
        return changed

    def toggle_source(self, source_type: ContextSourceType, enabled: bool) -> None:
        self.policy.set_source_enabled(source_type, enabled)
        self._save_policy()

    def purge_matching_policy(self, batch_size: int = 2000) -> int:
        """
        Radera tidigare lagrade events som numera blockeras av aktiv policy, och allt som bara
        vilade på dem. Returnerar antal raderade händelser; hela utfallet står i ``last_purge_report``.

        En regel som inte går att tolka stoppar rensningen innan något raderas: grinden avvisar
        då alla nya händelser, men lagrad data får aldrig raderas på grund av en trasig regel.
        """
        with self.lock:
            blocked_ids: List[str] = []
            for batch in self.store.iter_event_batches(batch_size):
                for evt in batch:
                    decision = self.policy.evaluate(evt)
                    if decision.matched_rule_id.startswith("rule_error:"):
                        raise ValueError(f"Rensningen avbröts utan att radera något. {decision.reason}")
                    if not decision.allowed:
                        blocked_ids.append(evt.event_id)
            return self.purge_events(blocked_ids)["events"]

    def purge_events(self, event_ids: Sequence[str]) -> Dict[str, int]:
        """Radera händelser och allt som bara vilade på dem, i databas och minnesfiler."""
        with self.lock:
            return self._after_removal(self.store.purge_events(event_ids))

    def purge_text(self, needle: str) -> Dict[str, int]:
        """Radera allt som innehåller texten, i varje lager. Kräver minst tre tecken."""
        with self.lock:
            return self._after_removal(self.store.purge_text(needle))

    def delete_card(self, canonical_key: str) -> Dict[str, int]:
        """Ta bort ett kort med påståenden och kanter. Händelser och episoder ligger kvar till sin gräns."""
        with self.lock:
            self.store.last_purged_event_ids = []
            return self._after_removal(self.store.delete_node(canonical_key))

    def _after_removal(self, report: Dict[str, int]) -> Dict[str, int]:
        """Städa det som härleds ur lagret: dagslogg, poäng, minnesfiler, FTS-index och WAL."""
        report["shard_lines"] = self.memory_files.remove_events_from_shards(self.store.last_purged_event_ids)
        self._rescore_all()
        self._sync_memory_files()
        self.store.compact_storage()
        self.last_purge_report = dict(report)
        return report

    def _rescore_all(self, now: Optional[datetime] = None) -> int:
        """
        Räkna om centralitet och poäng för alla kort. Bara poäng och nivå skrivs, i en transaktion;
        påståenden och sökindex berörs inte. Kort vars poäng inte ändrats skrivs inte alls.
        """
        all_nodes = self.store.get_all_nodes()
        cent = GraphCentralityCalculator.compute(
            [n.node_id for n in all_nodes],
            self.store.get_all_edge_tuples(),
        )
        moment = now or utc_now()
        changed: List[KnowledgeNode] = []
        for node in all_nodes:
            before = (node.usefulness, node.is_evergreen)
            deg = self.store.get_node_degree(node.node_id, cap=4)  # poängen räknar högst fyra kanter
            node.usefulness = self.scorer.score(node, degree=deg, centrality=cent.get(node.node_id, 0.0), now=moment)
            node.is_evergreen = node.usefulness.composite_score >= self.config.evergreen_threshold
            if (node.usefulness, node.is_evergreen) != before:
                changed.append(node)
        self.store.update_scores(changed)
        return len(all_nodes)

    def _sync_memory_files(self) -> None:
        if not self.memory_files.enabled:
            return
        self.memory_files.sync_present_context(
            self.store.get_recent_episodes(minutes=self.config.present_window_minutes),
            self.config.present_window_minutes,
        )
        self.memory_files.sync_evergreen_kb(
            self.store.get_top_nodes(limit=25, min_usefulness=self.config.canonical_threshold)
        )

    # -- Åtkomst --

    def api_token(self) -> str:
        """Hemlig nyckel för HTTP-API:t. Skapas vid första anropet och ligger bredvid databasen."""
        if self._api_token is None:
            if self.store.db_path == ":memory:":
                self._api_token = secrets.token_urlsafe(32)
            else:
                path = Path(self.store.db_path).parent / "api_token"
                if path.exists():
                    self._api_token = path.read_text(encoding="utf-8").strip() or None
                if self._api_token is None:
                    self._api_token = secrets.token_urlsafe(32)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(self._api_token, encoding="utf-8")
                    os.replace(tmp, path)
        return self._api_token

    # -- Ingestion --

    def _assign_session(self, event: RawContextEvent) -> None:
        """
        Ge händelsen dess session. En session är ett sammanhängande arbetspass: den fortsätter så
        länge händelserna kommer tätare än ``session_gap_minutes`` och gäller alla insamlare
        gemensamt. Ett sessionsnamn som anroparen själv valt lämnas orört.
        """
        if event.session_id not in AUTO_SESSION_IDS:
            return
        if self._session is None:
            self._session = self.store.latest_generated_session()
        gap = timedelta(minutes=self.config.session_gap_minutes)
        if self._session is not None and abs(event.timestamp - self._session[1]) <= gap:
            session_id, last = self._session
            self._session = (session_id, max(last, event.timestamp))
        else:
            session_id = "ses_" + hashlib.sha1(event.timestamp.isoformat().encode("utf-8")).hexdigest()[:12]
            self._session = (session_id, event.timestamp)
        event.session_id = session_id

    NOTE_KINDS = {
        "decision": EventKind.DECISION,
        "pitfall": EventKind.ERROR_SEEN,
        "goal": EventKind.DOMAIN_GOAL,
        "note": EventKind.NOTE,
    }

    def note(
        self,
        kind: str,
        text: str,
        workspace: Optional[str] = None,
        actor: str = "user",
        tags: Sequence[str] = (),
    ) -> IngestPipelineResult:
        """
        Egen anteckning: ett beslut, en fallgrop, ett mål eller en fri anteckning. Går genom samma
        grind och pipeline som allt annat. En agent anger ``actor="agent:<namn>"``; dess påståenden
        lagras då som ``claimed`` och dina som ``observed``.
        """
        if kind not in self.NOTE_KINDS:
            raise ValueError(f"Okänt slag {kind!r}. Välj bland: {', '.join(sorted(self.NOTE_KINDS))}.")
        if not text.strip():
            raise ValueError("Anteckningen saknar text.")
        return self.ingest_sync(
            RawContextEvent(
                session_id="auto",
                source_type=ContextSourceType.CHAT_AGENT if actor.startswith("agent:") else ContextSourceType.SYSTEM,
                kind=self.NOTE_KINDS[kind],
                app_name="ctxkb_note",
                workspace=workspace,
                content=text.strip(),
                actor=actor,
                tags=[t for t in tags if t.strip()],
            )
        )

    def extension_recent(self, seconds: float = 10.0) -> bool:
        """Sant om webbläsartillägget rapporterat en sida de senaste sekunderna (samma aktivitet som fönstret visar)."""
        return self._last_extension_event is not None and (time.monotonic() - self._last_extension_event) <= seconds

    def record_dwell(self, url: str, seconds: float) -> Dict[str, Any]:
        """
        Lägg vistelsetid på det senaste lagrade besöket på adressen. När summan passerar
        ``read_dwell_seconds`` skapas en händelse som säger att sidan lästes; den går genom grinden
        som allt annat och ger sidan ett eget kort (eller en iakttagelse på repots kort).
        En adress utan lagrat besök, t.ex. en som policyn stoppat, ger ingenting.
        """
        seconds = max(0.0, min(float(seconds), float(self.config.max_dwell_seconds)))
        with self.lock:
            clean_url = self.policy.redact_url(url)[0] if self.config.redact_secrets_by_default else url
            visit = self.store.find_latest_event_by_url(clean_url)
            if visit is None:
                return {"matched": False}
            before = float(visit.metadata.get("dwell_seconds", 0) or 0)
            total = round(before + seconds, 1)
            visit.metadata["dwell_seconds"] = total
            self.store.update_event_metadata(visit.event_id, visit.metadata)
            read_event_id = None
            threshold = self.config.read_dwell_seconds
            if before < threshold <= total and not visit.metadata.get("read"):
                result = self.ingest_sync(
                    RawContextEvent(
                        session_id="auto",
                        source_type=ContextSourceType.BROWSER,
                        kind=EventKind.URL_VISIT,
                        app_name=visit.app_name,
                        profile_name=visit.profile_name,
                        window_title=visit.window_title,
                        is_incognito=visit.is_incognito,
                        url=visit.url,
                        content=f"Läste {visit.window_title or visit.url} i {max(1, int(total // 60))} min",
                        metadata={"read": True, "dwell_seconds": total},
                    )
                )
                read_event_id = result.event_id if result.accepted else None
            return {"matched": True, "dwell_seconds": total, "read_event_id": read_event_id}

    _CLONE_RE = re.compile(r"^git\s+clone\s+\S", re.IGNORECASE)
    _TEST_RE = re.compile(
        r"^(?:python(?:3|\.exe)?\s+-m\s+(?:pytest|unittest)|pytest|py\.test|(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:test|build)"
        r"|cargo\s+(?:test|build)|go\s+(?:test|build)|dotnet\s+(?:test|build)|make\b|tox\b|nox\b)",
        re.IGNORECASE,
    )
    # Kommandon som aldrig blir verktygskort: skalets egna och rena förflyttningar.
    _NOT_TOOLS = frozenset({
        "cd", "ls", "dir", "cls", "clear", "echo", "pwd", "exit", "cat", "type", "set", "mkdir", "md", "rm", "del",
        "cp", "mv", "copy", "move", "start", "where", "which", "history", "help", "man", "ctxkb",
    })

    @staticmethod
    def _workspace_for(cwd: Optional[str]) -> Optional[str]:
        """Namnet på närmaste mapp uppåt som är ett git-repo, om någon."""
        if not cwd:
            return None
        current = Path(cwd)
        for _ in range(8):
            try:
                if (current / ".git").exists():
                    return current.name
            except OSError:
                return None
            if current.parent == current:
                return None
            current = current.parent
        return None

    def shell_command(
        self,
        command: str,
        cwd: Optional[str] = None,
        exit_code: int = 0,
        shell: str = "powershell",
    ) -> List[IngestPipelineResult]:
        """
        Ta emot ett kommando från skalkroken. Bara det som säger något blir en händelse:
        en lyckad ``git clone`` (klon), ett kommando som slutar med felkod (fallgrop) och en lyckad
        test- eller byggkörning (arbetsläge). Övriga kommandon lagras aldrig; de räknas bara, och
        ett verktyg som använts ``tool_card_after_uses`` gånger får ett kort.
        """
        command = (command or "").strip()
        if not command:
            return []
        workspace = self._workspace_for(cwd)
        results: List[IngestPipelineResult] = []

        def emit(kind: EventKind, content: str, **extra: Any) -> None:
            results.append(
                self.ingest_sync(
                    RawContextEvent(
                        session_id="auto",
                        source_type=ContextSourceType.TERMINAL,
                        kind=kind,
                        app_name=shell,
                        content=content[:600],
                        **extra,
                    )
                )
            )

        clone_source = None
        if self._CLONE_RE.match(command):
            # Adressen är det första ordet som ser ut som en fjärradress; flaggor och deras värden hoppas över.
            words = [w.strip("'\"") for w in command.split()[2:]]
            remote = [w for w in words if "://" in w or re.match(r"^[\w.-]+@[\w.-]+:", w)]
            local = [w for w in words if not w.startswith("-") and ("/" in w or "\\" in w)]
            clone_source = (remote or local or [None])[0]
        if int(exit_code) == 0 and clone_source:
            repo_url = normalize_git_url(clone_source)
            emit(EventKind.REPO_CLONE, f"git clone {repo_url}", url=repo_url, workspace=workspace, metadata={"repo_url": repo_url})
        elif int(exit_code) != 0:
            emit(EventKind.ERROR_SEEN, f"Kommandot misslyckades med kod {int(exit_code)}: {command}", workspace=workspace)
        elif self._TEST_RE.match(command):
            emit(EventKind.CODE_CONTEXT, f"Körde utan fel: {command}", workspace=workspace)

        binary = re.split(r"[\s|;&]", command, 1)[0].strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
        binary = binary[:-4] if binary.endswith(".exe") else binary
        if re.fullmatch(r"[a-z0-9][a-z0-9._+-]{1,30}", binary or "") and binary not in self._NOT_TOOLS:
            memory = self.collector_memory("shell")
            key = hashlib.sha1(binary.encode("utf-8")).hexdigest()
            uses = int(memory.get(key) or 0) + 1
            memory.set_many({key: str(uses)})
            if uses == self.config.tool_card_after_uses:
                emit(
                    EventKind.NOTE,
                    f"Verktyget {binary} har använts {uses} gånger i terminalen",
                    metadata={"tool": binary},
                )
        return results

    def collector_memory(self, collector: str) -> "CollectorMemory":
        """Minne mellan starter för en insamlare. Det enda en insamlare får spara, och bara genom motorn."""
        return CollectorMemory(self, collector)

    def _save_policy(self) -> None:
        self.store.save_policy(self.policy)
        self._policy_stamp = self.store.policy_updated_at()

    def _refresh_policy(self) -> None:
        """Läs om policyn om en annan process (t.ex. CLI:t bredvid en igångvarande tjänst) har ändrat den."""
        stamp = self.store.policy_updated_at()
        if stamp != self._policy_stamp:
            stored = self.store.load_policy()
            if stored is not None:
                self.policy = stored
            self._policy_stamp = stamp

    async def ingest(self, event: RawContextEvent) -> IngestPipelineResult:
        """
        Ta emot en händelse i en enda transaktion: antingen finns hela händelsen i lagret efteråt,
        eller ingenting av den. Minnesfilerna skrivs först när transaktionen är genomförd.
        """
        self._refresh_policy()
        self._assign_session(event)
        if event.source_type == ContextSourceType.BROWSER and event.url:
            # Tillägget rapporterar. Noteras oavsett om händelsen sedan godkänns, så att fönsterinsamlaren
            # aldrig fyller i en sida som policyn just stoppat.
            self._last_extension_event = time.monotonic()
        ctx = IngestPipelineContext(
            event=event,
            store=self.store,
            policy=self.policy,
            scorer=self.scorer,
            auditor=self.auditor,
            memory_files=self.memory_files,
            config=self.config,
        )
        with self.store.transaction():
            result = await self.pipeline.run(ctx)
        for hook in ctx.post_commit:
            try:
                hook()
            except Exception as exc:  # noqa: BLE001 - lagret är sanningen; filerna skrivs om vid nästa tillfälle
                result.errors.append(f"Minnesfil kunde inte skrivas: {type(exc).__name__}: {exc}")
        return result

    def ingest_sync(self, event: RawContextEvent) -> IngestPipelineResult:
        """
        Synkront intag, från vilken tråd som helst. Pipelinens steg väntar aldrig på asynkron I/O, så
        korutinen drivs direkt utan händelseloop. Skulle ett eget steg ändå göra det avbryts försöket
        (transaktionen rullas tillbaka) och händelsen körs om i en händelseloop.
        """
        with self.lock:
            coro = self.ingest(event)
            try:
                coro.send(None)
            except StopIteration as done:
                return done.value
            coro.close()
            return asyncio.run(self.ingest(event))

    def poll_collector(self, collector: CollectorProtocol) -> List[IngestPipelineResult]:
        # Insamlaren läser utanför låset (den kan vänta på git eller Win32); intaget sker under det.
        events = collector.poll()
        results = [self.ingest_sync(evt) for evt in events]
        # Först när händelserna är mottagna får insamlaren spara att den sett dem. Kastar intaget
        # kommer händelserna igen vid nästa avläsning.
        acknowledge = getattr(collector, "acknowledge", None)
        if callable(acknowledge):
            with self.lock:
                acknowledge()
        return results

    # -- Knowledge Base: feedback, förklaring & underhåll --

    def record_feedback(
        self,
        canonical_key: str,
        helpful: bool,
        confirm_fact: bool = False,
    ) -> Optional[KnowledgeNode]:
        node = self.store.get_node_by_key(canonical_key)
        if node is None:
            return None
        if helpful:
            node.helpful_votes += 1
        else:
            node.unhelpful_votes += 1
        if confirm_fact:
            # Du bekräftar det kortet säger just nu: kortet och dess påståenden blir bekräftade.
            node.verification_status = VerificationStatus.USER_CONFIRMED
            for claim in node.claims:
                claim.status = VerificationStatus.USER_CONFIRMED

        all_nodes = self.store.get_all_nodes()
        cent = GraphCentralityCalculator.compute(
            [n.node_id for n in all_nodes],
            self.store.get_all_edge_tuples(),
        )
        deg = self.store.get_node_degree(node.node_id)
        node.usefulness = self.scorer.score(node, degree=deg, centrality=cent.get(node.node_id, 0.0))
        node.is_evergreen = node.usefulness.composite_score >= self.config.evergreen_threshold
        self.store.upsert_node(node)
        if self.memory_files.enabled:
            self.memory_files.sync_evergreen_kb(
                self.store.get_top_nodes(limit=25, min_usefulness=self.config.canonical_threshold)
            )
        return node

    def explain_node(self, canonical_key: str) -> str:
        node = self.store.get_node_by_key(canonical_key)
        if node is None:
            return f"Hittade ingen nod med nyckel {canonical_key!r}."
        return self.scorer.explain(node)

    def maintain(self, reference_time: Optional[datetime] = None) -> Dict[str, Any]:
        """
        Underhåll: räkna om poäng, tillämpa livslängd per lager, synka minnesfiler och städa lagringen.
        """
        with self.lock:
            now = reference_time or utc_now()
            recalculated = self._rescore_all(now)
            retention = self.store.apply_retention(
                now,
                event_days=self.config.raw_event_retention_days,
                episode_days=self.config.episode_retention_days,
                debt_days=self.config.resolved_debt_retention_days,
            )
            retention["shard_lines"] = self.memory_files.remove_events_from_shards(self.store.last_purged_event_ids)
            cutoff_date = (now - timedelta(days=self.config.raw_event_retention_days)).strftime("%Y-%m-%d")
            retention["shard_files"] = self.memory_files.prune_shards(cutoff_date)
            self._sync_memory_files()
            self.store.compact_storage()
            return {
                "nodes_recalculated": recalculated,
                "raw_events_pruned": retention["events_deleted"] + retention["noise_events"],
                "retention": retention,
                "stats": self.store.get_stats(),
            }

    # -- Kommunikationsskuld & Handoff --

    def audit_handoff_file(
        self,
        file_path: str | Path,
        *,
        workspace: str = "global",
        source_actor: str = "agent:planner",
        target_actor: str = "agent:coder",
        save_to_db: bool = True,
    ) -> CommunicationDebtRecord:
        record = self.auditor.audit_file(
            file_path,
            workspace=workspace,
            source_actor=source_actor,
            target_actor=target_actor,
        )
        if save_to_db and record.verdict != "PASS":
            self.store.save_comm_debt(record)
        return record

    def build_handoff_contract(
        self,
        workspace: str,
        target_actor: str,
        domain_outcome_dod: Sequence[str],
        explicit_non_negotiables: Sequence[str] = (),
        resolve_debts: bool = False,
    ) -> HandoffContract:
        debts = self.store.get_open_comm_debt(workspace=workspace, limit=5)
        pkt = self.assemble_mode("prompt_compiler", query=workspace, workspace=workspace, token_budget=1200)
        contract = self.auditor.compile_handoff_contract(
            workspace=workspace,
            target_actor=target_actor,
            domain_outcome_dod=domain_outcome_dod,
            self_contained_context=pkt.render_prompt(),
            debts=debts,
            explicit_non_negotiables=explicit_non_negotiables,
        )
        if resolve_debts and debts:
            self.store.resolve_comm_debt([d.debt_id for d in debts])
        return contract

    # -- Lägen --

    def load_modes_file(self, path: str | Path) -> List[str]:
        loaded: List[str] = []
        for mode in load_modes_from_json(path):
            self.registry.register_mode(mode)
            loaded.append(mode.name)
        return loaded

    def compose_custom_mode(
        self,
        name: str,
        description: str,
        blocks: Sequence[ContextBlockProtocol],
        directives: Sequence[str],
        token_budget: int = 1500,
        register: bool = True,
    ) -> ComposableContextMode:
        mode = ComposableContextMode(
            name=name,
            description=description,
            blocks=blocks,
            system_directives=directives,
            default_token_budget=token_budget,
        )
        if register:
            self.registry.register_mode(mode)
        return mode

    def assemble_mode(
        self,
        mode_name: str,
        query: str = "",
        token_budget: Optional[int] = None,
        **params: Any,
    ) -> ContextPacket:
        mode = self.registry.get_mode(mode_name)
        return mode.assemble(self.store, query=query, token_budget=token_budget, **params)

    def status_summary(self) -> str:
        stats = self.store.get_stats()
        active_rules = sum(1 for r in self.policy.rules if r.enabled)
        return (
            f"ContextKB Engine Status\n"
            f"  DB:                 {self.store.db_path}\n"
            f"  Minnesfiler:        {self.memory_files.base_dir or 'inaktiverat'}\n"
            f"  Events lagrade:     {stats['events']}\n"
            f"  Episoder:           {stats['episodes']}\n"
            f"  Kunskapsnoder:      {stats['knowledge_nodes']} "
            f"(tiers={stats['tiers']}, snitt-usefulness={stats['avg_node_usefulness']})\n"
            f"  Grafkanter:         {stats['knowledge_edges']}\n"
            f"  Öppen comm-skuld:   {stats['open_comm_debt']}\n"
            f"  Policy-regler:      {active_rules}/{len(self.policy.rules)} aktiva\n"
            f"  Registrerade lägen: {len(self.registry.list_modes())} ({', '.join(sorted(self.registry.list_modes()))})"
        )

    def close(self) -> None:
        self.store.close()
