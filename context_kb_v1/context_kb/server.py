# -*- coding: utf-8 -*-
"""
Lokal HTTP JSON-brygga på 127.0.0.1:8765 (ren Python stdlib, noll extra beroenden).

Används av:
  - Chrome / Chrome Canary Extension (browser_bridge/) för realtids-URL + exakt is_incognito
  - Chrome DevTools-snippets / IDE-scripts / framtida desktop-UI
  - CLI och lokala AI-agenter (Claude Code, Gemini CLI, Codex)

Endpoints:
  GET  /health         -> Hälsokontroll & protokollstatus
  GET  /status         -> Sammanfattning av DB, tiers, comm-skuld & lägen
  GET  /policy         -> UI-redo JSON-schema över alla regler och källor
  POST /policy/toggle  -> Slå på/av regel eller datakälla
  POST /policy/rule    -> Lägg till ny CaptureRule
  POST /policy/purge   -> Rensa retroaktivt redan lagrade blockerade händelser
  POST /ingest         -> Ta emot RawContextEvent i realtid
  POST /assemble       -> Montera tokenbudgeterat ContextPacket för valt läge
  GET  /kb/search?q=.. -> FTS5-sökning i kunskapsbasen
  GET  /kb/top         -> Högst värderade kunskapsnoder
  POST /kb/feedback    -> Registrera hjälpsam/ohjälpsam-feedback & bekräfta fakta
  POST /debt/audit     -> Kör kommunikationsskuldsrevisorn på text/plan
  POST /handoff        -> Generera självbärande HandoffContract
  GET  /modes          -> Lista registrerade användningssätt
"""

from __future__ import annotations

import json
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .engine import ContextEngine
from .models import ContextSourceType, RawContextEvent
from .policy import CaptureRule

logger = logging.getLogger(__name__)


def create_http_server(
    engine: ContextEngine,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Skapa en trådad lokal HTTP-server bunden till ``engine``."""
    lock = threading.Lock()

    class ContextKBHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("HTTP %s - " + fmt, self.address_string(), *args)

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)

            try:
                with lock:
                    if path == "/health":
                        self._send_json(200, {"status": "healthy", "registry": engine.registry.to_dict()})
                    elif path == "/status":
                        self._send_json(
                            200,
                            {
                                "summary": engine.status_summary(),
                                "stats": engine.store.get_stats(),
                                "modes": engine.registry.list_modes(),
                            },
                        )
                    elif path == "/policy":
                        self._send_json(200, engine.policy.to_ui_schema())
                    elif path == "/modes":
                        self._send_json(200, {"modes": engine.registry.list_modes()})
                    elif path == "/kb/top":
                        limit = int(qs.get("limit", ["10"])[0])
                        min_u = float(qs.get("min_usefulness", ["0.0"])[0])
                        nodes = engine.store.get_top_nodes(limit=limit, min_usefulness=min_u)
                        self._send_json(200, {"nodes": [n.model_dump(mode="json") for n in nodes]})
                    elif path == "/kb/search":
                        q = qs.get("q", [""])[0]
                        limit = int(qs.get("limit", ["8"])[0])
                        nodes = engine.store.search_nodes(q, limit=limit)
                        self._send_json(200, {"query": q, "nodes": [n.model_dump(mode="json") for n in nodes]})
                    else:
                        self._send_json(404, {"error": f"Okänd endpoint: {path}"})
            except Exception as exc:
                self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            try:
                body = self._read_json()
                with lock:
                    if path == "/ingest":
                        event = RawContextEvent.model_validate(body)
                        result = engine.ingest_sync(event)
                        self._send_json(200, result.to_dict())

                    elif path == "/assemble":
                        mode_name = body.get("mode", "present_quick_ask")
                        query = body.get("query", "")
                        budget = body.get("token_budget")
                        extra = {
                            k: v for k, v in body.items()
                            if k not in {"mode", "query", "token_budget"}
                        }
                        packet = engine.assemble_mode(mode_name, query=query, token_budget=budget, **extra)
                        self._send_json(
                            200,
                            {
                                "packet": packet.model_dump(mode="json"),
                                "rendered_prompt": packet.render_prompt(),
                            },
                        )

                    elif path == "/policy/toggle":
                        if "rule_id" in body:
                            ok = engine.toggle_capture_rule(str(body["rule_id"]), bool(body["enabled"]))
                            self._send_json(200 if ok else 404, {"updated": ok, "policy": engine.policy.to_ui_schema()})
                        elif "source_type" in body:
                            engine.toggle_source(ContextSourceType(body["source_type"]), bool(body["enabled"]))
                            self._send_json(200, {"updated": True, "policy": engine.policy.to_ui_schema()})
                        else:
                            self._send_json(400, {"error": "Ange 'rule_id' eller 'source_type' + 'enabled'"})

                    elif path == "/policy/rule":
                        rule = CaptureRule.model_validate(body)
                        engine.add_capture_rule(rule)
                        self._send_json(200, {"added": rule.rule_id, "policy": engine.policy.to_ui_schema()})

                    elif path == "/policy/purge":
                        deleted = engine.purge_matching_policy()
                        self._send_json(200, {"purged_events": deleted})

                    elif path == "/kb/feedback":
                        node = engine.record_feedback(
                            canonical_key=str(body["canonical_key"]),
                            helpful=bool(body.get("helpful", True)),
                            confirm_fact=bool(body.get("confirm_fact", False)),
                        )
                        if node is None:
                            self._send_json(404, {"error": "Noden hittades inte"})
                        else:
                            self._send_json(200, {"node": node.model_dump(mode="json")})

                    elif path == "/debt/audit":
                        record = engine.auditor.audit_text(
                            str(body.get("text", "")),
                            workspace=str(body.get("workspace", "global")),
                            source_actor=str(body.get("source_actor", "agent:planner")),
                            target_actor=str(body.get("target_actor", "agent:coder")),
                            artifact_ref=str(body.get("artifact_ref", "inline_prompt")),
                            artifact_lines=body.get("artifact_lines"),
                            written_by_other_agent=bool(body.get("written_by_other_agent", True)),
                        )
                        if body.get("save", True) and record.verdict != "PASS":
                            engine.store.save_comm_debt(record)
                        self._send_json(200, record.model_dump(mode="json"))

                    elif path == "/handoff":
                        contract = engine.build_handoff_contract(
                            workspace=str(body.get("workspace", "global")),
                            target_actor=str(body.get("target_actor", "agent:coder")),
                            domain_outcome_dod=list(body.get("domain_outcome_dod", [])),
                            explicit_non_negotiables=list(body.get("explicit_non_negotiables", [])),
                            resolve_debts=bool(body.get("resolve_debts", False)),
                        )
                        self._send_json(
                            200,
                            {
                                "contract": contract.model_dump(mode="json"),
                                "markdown": contract.render_markdown(),
                            },
                        )
                    else:
                        self._send_json(404, {"error": f"Okänd endpoint: {path}"})
            except Exception as exc:
                self._send_json(400, {"error": f"{type(exc).__name__}: {exc}"})

    return ThreadingHTTPServer((host, port), ContextKBHandler)
