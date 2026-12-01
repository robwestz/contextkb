# -*- coding: utf-8 -*-
"""
Praktiskt kommandoradsgränssnitt för ContextKB.

Exempel:
    python -m context_kb init
    python -m context_kb status
    python -m context_kb ingest --source browser --kind repo_explore --app chrome --url https://github.com/dream-num/univer --content "Utforskar univer"
    python -m context_kb ask "Vad kan univer användas till?" --mode present_quick_ask
    python -m context_kb audit-handoff plan.md --workspace myproj --target agent:coder
    python -m context_kb policy list
    python -m context_kb policy toggle rule_chrome_canary_incognito --disable
    python -m context_kb kb top
    python -m context_kb token
    python -m context_kb serve --port 8765
    python -m context_kb watch --interval 1.0
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from .collectors import DocumentCollector, GitWorkspaceCollector, WindowsActiveWindowCollector
from .config import ContextEngineConfig
from .engine import ContextEngine
from .models import ContextSourceType, EventKind, RawContextEvent, RuleAction
from .policy import CaptureRule
from .server import create_http_server


def _build_engine(args: argparse.Namespace) -> ContextEngine:
    cfg = ContextEngineConfig(
        data_dir=args.data_dir,
        db_path=args.db_path,
        memory_dir=args.memory_dir,
        custom_modes_path=getattr(args, "modes_file", None),
    )
    return ContextEngine(config=cfg)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="context_kb",
        description="ContextKB — Lokal stream-of-consciousness kontextdatabas & växande kunskapsbas",
    )
    p.add_argument("--data-dir", default=str(Path.home() / ".context_kb"), help="Bas-mapp för DB & minnesfiler")
    p.add_argument("--db-path", default=None, help="Överskrid SQLite-filsökväg")
    p.add_argument("--memory-dir", default=None, help="Överskrid mapp för rullande minnesfiler")
    p.add_argument("--modes-file", default=None, help="Valfri JSON-fil med egna användningssätt")
    p.add_argument("--json", action="store_true", dest="as_json", help="Skriv maskinläsbar JSON")

    sub = p.add_subparsers(dest="command", required=True)

    # init
    sub.add_parser("init", help="Initiera lokal databas, standardpolicy och minnesmapp")

    # status
    sub.add_parser("status", help="Visa status för kontextdatabas, policy, noder & lägen")

    # ingest
    p_ing = sub.add_parser("ingest", help="Mata in en händelse manuellt eller från skript")
    p_ing.add_argument("--source", required=True, choices=[s.value for s in ContextSourceType])
    p_ing.add_argument("--kind", required=True, choices=[k.value for k in EventKind])
    p_ing.add_argument("--app", required=True, help="Applikationsnamn, t.ex. chrome, chrome_canary, devin_ide")
    p_ing.add_argument("--title", default="", help="Fönstertitel")
    p_ing.add_argument("--url", default=None)
    p_ing.add_argument("--workspace", default=None)
    p_ing.add_argument("--session", default="default_session")
    p_ing.add_argument("--actor", default="user")
    p_ing.add_argument("--incognito", action="store_true")
    p_ing.add_argument("--tag", action="append", default=[])
    p_ing.add_argument("--content", default="")

    # ask / assemble
    p_ask = sub.add_parser("ask", help="Montera ett tokenbudgeterat kontextpaket för en fråga & läge")
    p_ask.add_argument("query", help="Fråga eller fokus")
    p_ask.add_argument("--mode", default="present_quick_ask", help="Användningssätt (t.ex. present_quick_ask, ide_meta_advisor)")
    p_ask.add_argument("--budget", type=int, default=None, help="Max tokenbudget")
    p_ask.add_argument("--session", default=None)
    p_ask.add_argument("--workspace", default=None)
    p_ask.add_argument("--window-minutes", type=int, default=None)

    # audit-handoff
    p_aud = sub.add_parser("audit-handoff", help="Granska en plan/README/prompt för kommunikationsskuld (10–15 %-regeln & DoD)")
    p_aud.add_argument("file", help="Sökväg till plan-, README- eller promptfil")
    p_aud.add_argument("--workspace", default="global")
    p_aud.add_argument("--source-actor", default="agent:planner")
    p_aud.add_argument("--target-actor", default="agent:coder")
    p_aud.add_argument("--no-save", action="store_true")

    # handoff
    p_hnd = sub.add_parser("handoff", help="Kompilera ett självbärande HandoffContract med verifieringsgrind")
    p_hnd.add_argument("--workspace", required=True)
    p_hnd.add_argument("--target-actor", default="agent:coder")
    p_hnd.add_argument("--dod", action="append", required=True, help="Observerbart DoD-utfall (kan anges flera gånger)")
    p_hnd.add_argument("--resolve", action="store_true", help="Markera kopplade skulder som lösta")

    # policy
    p_pol = sub.add_parser("policy", help="Visa och styr inkluderings-/exkluderingsregler")
    pol_sub = p_pol.add_subparsers(dest="policy_cmd", required=True)
    pol_sub.add_parser("list", help="Lista källor och regler")
    p_ptog = pol_sub.add_parser("toggle", help="Slå på eller av en regel")
    p_ptog.add_argument("rule_id")
    grp = p_ptog.add_mutually_exclusive_group(required=True)
    grp.add_argument("--enable", action="store_true")
    grp.add_argument("--disable", action="store_true")
    p_padd = pol_sub.add_parser("add-exclude", help="Lägg till en ny exkluderingsregel")
    p_padd.add_argument("--id", required=True, dest="rule_id")
    p_padd.add_argument("--name", required=True)
    p_padd.add_argument("--app-pattern", default=None)
    p_padd.add_argument("--url-pattern", default=None)
    p_padd.add_argument("--title-pattern", default=None)
    p_padd.add_argument("--incognito-only", action="store_true")
    p_padd.add_argument("--priority", type=int, default=30)
    p_ppurge = pol_sub.add_parser(
        "purge", help="Radera retroaktivt det som numera blockeras, i alla lager (händelser, episoder, kort, kanter, filer)"
    )
    p_ppurge.add_argument("--text", default=None, help="Radera i stället allt som innehåller den här texten (minst tre tecken)")

    # kb
    p_kb = sub.add_parser("kb", help="Sök, granska, ge feedback och underhåll kunskapsbasen")
    kb_sub = p_kb.add_subparsers(dest="kb_cmd", required=True)
    p_kbtop = kb_sub.add_parser("top", help="Visa högst rankade kunskapsnoder")
    p_kbtop.add_argument("--limit", type=int, default=10)
    p_kbsearch = kb_sub.add_parser("search", help="Sök med FTS5 + usefulness")
    p_kbsearch.add_argument("query")
    p_kbsearch.add_argument("--limit", type=int, default=8)
    p_kbexp = kb_sub.add_parser("explain", help="Förklara exakt hur en nods usefulness beräknades")
    p_kbexp.add_argument("canonical_key")
    p_kbfb = kb_sub.add_parser("feedback", help="Stärk eller dämpa en kunskapsnod")
    p_kbfb.add_argument("canonical_key")
    p_kbfb.add_argument("--unhelpful", action="store_true")
    p_kbfb.add_argument("--confirm", action="store_true")
    kb_sub.add_parser("maintain", help="Kör PageRank, avklingning och livslängd per lager")
    p_kbdel = kb_sub.add_parser("delete", help="Ta bort ett kort med påståenden och kanter (händelser ligger kvar till sin gräns)")
    p_kbdel.add_argument("canonical_key")

    # mode
    p_mode = sub.add_parser("mode", help="Visa registrerade användningssätt")
    m_sub = p_mode.add_subparsers(dest="mode_cmd", required=True)
    m_sub.add_parser("list", help="Lista samtliga användningssätt")

    # note
    p_note = sub.add_parser("note", help="Anteckna ett beslut, en fallgrop, ett mål eller en fri anteckning")
    p_note.add_argument("kind", choices=["decision", "pitfall", "goal", "note"])
    p_note.add_argument("text")
    p_note.add_argument("--workspace", default=None, help="Projektet anteckningen gäller")
    p_note.add_argument("--actor", default="user", help="'user' eller 'agent:<namn>'; en agents anteckning lagras som påstående")
    p_note.add_argument("--tag", action="append", default=[])

    # token
    sub.add_parser("token", help="Skriv ut API-nyckeln som tillägget och skript ska skicka till HTTP-bryggan")

    # serve
    p_srv = sub.add_parser("serve", help="Starta lokal HTTP JSON-brygga för Chrome-extension & UI")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8765)
    p_srv.add_argument("--allow-remote", action="store_true", help="Tillåt bindning utanför loopback (token krävs alltid)")

    # watch
    p_w = sub.add_parser("watch", help="Starta lokal bakgrundsbevakning (Windows-fönster + valfri git-mapp + HTTP-brygga)")
    p_w.add_argument("--host", default="127.0.0.1")
    p_w.add_argument("--port", type=int, default=8765)
    p_w.add_argument("--allow-remote", action="store_true", help="Tillåt bindning utanför loopback (token krävs alltid)")
    p_w.add_argument("--interval", type=float, default=1.0, help="Poll-intervall i sekunder")
    p_w.add_argument("--git-root", default=None, help="Valfri mapp att bevaka efter git-repon")
    p_w.add_argument("--docs-root", action="append", default=[], help="Mapp att bevaka efter planer och instruktioner (kan anges flera gånger)")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = _build_engine(args)

    try:
        if args.command == "init":
            msg = {
                "initialized": True,
                "db_path": engine.store.db_path,
                "memory_dir": str(engine.memory_files.base_dir),
                "modes": list(engine.registry.list_modes().keys()),
            }
            print(json.dumps(msg, ensure_ascii=False, indent=2) if args.as_json else engine.status_summary())
            return 0

        if args.command == "status":
            if args.as_json:
                print(json.dumps({"stats": engine.store.get_stats(), "registry": engine.registry.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print(engine.status_summary())
            return 0

        if args.command == "ingest":
            evt = RawContextEvent(
                session_id=args.session,
                source_type=ContextSourceType(args.source),
                kind=EventKind(args.kind),
                app_name=args.app,
                window_title=args.title,
                is_incognito=args.incognito,
                url=args.url,
                workspace=args.workspace,
                actor=args.actor,
                tags=args.tag,
                content=args.content,
            )
            res = engine.ingest_sync(evt)
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
            return 0 if res.accepted else 2

        if args.command == "ask":
            params = {}
            if args.session:
                params["session_id"] = args.session
            if args.workspace:
                params["workspace"] = args.workspace
            if args.window_minutes:
                params["window_minutes"] = args.window_minutes
            pkt = engine.assemble_mode(args.mode, query=args.query, token_budget=args.budget, **params)
            if args.as_json:
                print(json.dumps({"packet": pkt.model_dump(mode="json"), "rendered_prompt": pkt.render_prompt()}, ensure_ascii=False, indent=2))
            else:
                print(pkt.render_prompt())
            return 0

        if args.command == "audit-handoff":
            rec = engine.audit_handoff_file(
                args.file,
                workspace=args.workspace,
                source_actor=args.source_actor,
                target_actor=args.target_actor,
                save_to_db=not args.no_save,
            )
            if args.as_json:
                print(rec.model_dump_json(indent=2))
            else:
                print(f"[{rec.verdict}] Kommunikationsskuld: {rec.debt_score:.3f} ({rec.artifact_ref})")
                print(f"  Rader: {rec.artifact_estimated_lines} | Förväntad lästäckning: ~{int(rec.expected_read_coverage * 100)}% (~{rec.estimated_unread_lines} olästa)")
                for r in rec.risk_reasons:
                    print(f"  - Risk: {r}")
                for fix in rec.required_fixes:
                    print(f"  * Åtgärd: {fix}")
            return 0 if rec.verdict == "PASS" else (1 if rec.verdict == "WARN" else 3)

        if args.command == "handoff":
            contract = engine.build_handoff_contract(
                workspace=args.workspace,
                target_actor=args.target_actor,
                domain_outcome_dod=args.dod,
                resolve_debts=args.resolve,
            )
            print(contract.model_dump_json(indent=2) if args.as_json else contract.render_markdown())
            return 0

        if args.command == "policy":
            if args.policy_cmd == "list":
                print(json.dumps(engine.policy.to_ui_schema(), ensure_ascii=False, indent=2))
            elif args.policy_cmd == "toggle":
                ok = engine.toggle_capture_rule(args.rule_id, enabled=bool(args.enable))
                print(json.dumps({"rule_id": args.rule_id, "updated": ok, "enabled": bool(args.enable)}, indent=2))
                return 0 if ok else 1
            elif args.policy_cmd == "add-exclude":
                rule = CaptureRule(
                    rule_id=args.rule_id,
                    name=args.name,
                    action=RuleAction.EXCLUDE,
                    priority=args.priority,
                    app_pattern=args.app_pattern,
                    url_pattern=args.url_pattern,
                    title_pattern=args.title_pattern,
                    is_incognito=True if args.incognito_only else None,
                )
                try:
                    engine.add_capture_rule(rule)
                except ValueError as exc:
                    print(str(exc), file=sys.stderr)
                    return 1
                print(json.dumps({"added": rule.rule_id}, indent=2))
            elif args.policy_cmd == "purge":
                try:
                    if args.text:
                        purged = engine.purge_text(args.text)["events"]
                    else:
                        purged = engine.purge_matching_policy()
                except ValueError as exc:
                    print(str(exc), file=sys.stderr)
                    return 1
                print(json.dumps({"purged_events": purged, "report": engine.last_purge_report}, indent=2))
            return 0

        if args.command == "kb":
            if args.kb_cmd == "top":
                nodes = engine.store.get_top_nodes(limit=args.limit)
                if args.as_json:
                    print(json.dumps([n.model_dump(mode="json") for n in nodes], ensure_ascii=False, indent=2))
                else:
                    for n in nodes:
                        print(f"[{n.usefulness.tier.value.upper():9s} {n.usefulness.composite_score:.2f}] {n.canonical_key:<36s} källor={','.join(n.sources_seen)}")
            elif args.kb_cmd == "search":
                nodes = engine.store.search_nodes(args.query, limit=args.limit)
                if args.as_json:
                    print(json.dumps([n.model_dump(mode="json") for n in nodes], ensure_ascii=False, indent=2))
                else:
                    for n in nodes:
                        print(f"[{n.usefulness.tier.value.upper():9s} {n.usefulness.composite_score:.2f}] {n.canonical_key} — {n.summary[:90]}")
            elif args.kb_cmd == "explain":
                print(engine.explain_node(args.canonical_key))
            elif args.kb_cmd == "feedback":
                node = engine.record_feedback(args.canonical_key, helpful=not args.unhelpful, confirm_fact=args.confirm)
                if node is None:
                    print(f"Hittade inte {args.canonical_key}", file=sys.stderr)
                    return 1
                print(engine.explain_node(args.canonical_key))
            elif args.kb_cmd == "maintain":
                res = engine.maintain()
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.kb_cmd == "delete":
                report = engine.delete_card(args.canonical_key)
                print(json.dumps({"deleted": report["nodes"] == 1, "report": report}, indent=2))
                return 0 if report["nodes"] == 1 else 1
            return 0

        if args.command == "mode":
            if args.mode_cmd == "list":
                if args.as_json:
                    print(json.dumps(engine.registry.list_modes(), ensure_ascii=False, indent=2))
                else:
                    print(engine.registry.describe())
            return 0

        if args.command == "note":
            res = engine.note(args.kind, args.text, workspace=args.workspace, actor=args.actor, tags=args.tag)
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
            return 0 if res.accepted else 2

        if args.command == "token":
            print(engine.api_token())
            return 0

        if args.command == "serve":
            srv = create_http_server(engine, host=args.host, port=args.port, allow_remote=args.allow_remote)
            print(f"ContextKB HTTP-brygga igång på http://{args.host}:{args.port} (Ctrl+C för att avsluta)")
            print("Alla anrop kräver token. Kör 'ctxkb token' och klistra in den i tilläggets inställningar.")
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                srv.shutdown()
            return 0

        if args.command == "watch":
            srv = create_http_server(engine, host=args.host, port=args.port, allow_remote=args.allow_remote)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            collectors = [WindowsActiveWindowCollector(browser_reported=engine.extension_recent)]
            if args.docs_root:
                collectors.append(DocumentCollector(args.docs_root, memory=engine.collector_memory("document_watcher")))
            if args.git_root:
                collectors.append(GitWorkspaceCollector(args.git_root, memory=engine.collector_memory("git_workspace")))
            print(f"ContextKB watch aktivt: HTTP http://{args.host}:{args.port} + {len(collectors)} lokala insamlare (Ctrl+C avslutar)")
            print("Alla anrop kräver token. Kör 'ctxkb token' och klistra in den i tilläggets inställningar.")
            # Underhållet (centralitet, poäng, livslängd, minnesfiler) körs vid start och därefter med jämna mellanrum.
            maintenance_every = max(1, engine.config.maintenance_interval_minutes) * 60
            next_maintenance = time.monotonic()
            try:
                while True:
                    if time.monotonic() >= next_maintenance:
                        engine.maintain()
                        next_maintenance = time.monotonic() + maintenance_every
                    for col in collectors:
                        engine.poll_collector(col)
                    time.sleep(args.interval)
            except KeyboardInterrupt:
                srv.shutdown()
            return 0

        return 0
    finally:
        engine.close()
