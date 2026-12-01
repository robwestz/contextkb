# -*- coding: utf-8 -*-
"""
Lokal HTTP JSON-brygga på 127.0.0.1:8765 (ren Python stdlib, noll extra beroenden).

Åtkomst (fas 1b i docs/FORSLAG.md):
  - Varje anrop utom ``GET /health`` kräver ``Authorization: Bearer <token>``. Token skapas av
    motorn och ligger i filen ``api_token`` bredvid databasen (``ctxkb token`` skriver ut den).
  - Anrop med en ``Origin`` från en webbsida avvisas alltid, även med rätt token. Webbläsartillägg
    (``chrome-extension://…``) släpps igenom med token. Är ``CTXKB_API_ALLOWED_ORIGINS`` satt gäller
    enbart de ursprung som står där.
  - Servern binder bara till loopback om inte ``allow_remote=True`` anges uttryckligen.

Endpoints:
  GET  /health         -> Hälsokontroll (öppen; registerdetaljer bara med token)
  GET  /status         -> Sammanfattning av DB, tiers, comm-skuld & lägen
  GET  /policy         -> UI-redo JSON-schema över alla regler och källor
  POST /policy/toggle  -> Slå på/av regel eller datakälla
  POST /policy/rule    -> Lägg till ny CaptureRule (ogiltiga mönster avvisas)
  POST /policy/purge   -> Rensa retroaktivt det som blockeras, i alla lager. Med {"text": "..."}: allt som innehåller texten
  POST /kb/delete      -> Ta bort ett kort med påståenden och kanter
  POST /ingest         -> Ta emot RawContextEvent i realtid
  POST /dwell          -> Vistelsetid på en sida: {url, seconds} (från tillägget)
  POST /shell          -> Ett kommando från skalkroken: {command, cwd, exit_code, shell}
  POST /note           -> Egen anteckning: {kind: decision|pitfall|goal|note, text, workspace, actor, tags}
  POST /assemble       -> Montera tokenbudgeterat ContextPacket för valt läge
  GET  /kb/search?q=.. -> FTS5-sökning i kunskapsbasen
  GET  /kb/top         -> Högst värderade kunskapsnoder
  POST /kb/feedback    -> Registrera hjälpsam/ohjälpsam-feedback & bekräfta fakta
  POST /debt/audit     -> Kör kommunikationsskuldsrevisorn på text/plan
  POST /handoff        -> Generera självbärande HandoffContract
  GET  /modes          -> Lista registrerade användningssätt
"""

from __future__ import annotations

import hmac
import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Sequence
from urllib.parse import parse_qs, urlparse

from .engine import ContextEngine
from .models import ContextSourceType, RawContextEvent
from .policy import CaptureRule

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
EXTENSION_SCHEMES = ("chrome-extension://", "moz-extension://")
MAX_BODY_BYTES = 1_000_000


def create_http_server(
    engine: ContextEngine,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    token: Optional[str] = None,
    allowed_origins: Optional[Sequence[str]] = None,
    allow_remote: bool = False,
) -> ThreadingHTTPServer:
    """Skapa en trådad lokal HTTP-server bunden till ``engine``."""
    if host not in LOOPBACK_HOSTS and not allow_remote:
        raise ValueError(
            f"Servern binder bara till loopback ({', '.join(sorted(LOOPBACK_HOSTS))}). "
            f"Fick {host!r}; ange allow_remote=True (CLI: --allow-remote) om det är avsikten."
        )
    api_token = token or engine.api_token()
    origins = frozenset(allowed_origins if allowed_origins is not None else engine.config.allowed_origins())
    lock = engine.lock

    def origin_allowed(origin: Optional[str]) -> bool:
        if origin is None:
            return True  # CLI, skript och andra klienter utanför webbläsaren
        if origins:
            return origin in origins
        return origin.startswith(EXTENSION_SCHEMES)

    class ContextKBHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("HTTP %s - " + fmt, self.address_string(), *args)

        def _cors_headers(self) -> None:
            origin = self.headers.get("Origin")
            if origin and origin_allowed(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors_headers()
            self.end_headers()
            self.wfile.write(body)

        def _has_token(self) -> bool:
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return False
            return hmac.compare_digest(header[7:].strip().encode("utf-8"), api_token.encode("utf-8"))

        def _discard_body(self) -> None:
            """Läs ut en eventuell förfrågningskropp så att klienten hinner ta emot avslaget."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if 0 < length <= MAX_BODY_BYTES:
                self.rfile.read(length)
            elif length > MAX_BODY_BYTES:
                self.close_connection = True

        def _guard(self, public: bool = False) -> bool:
            """Släpp bara igenom anrop från tillåtet ursprung med giltig token. Svarar själv vid avslag."""
            if not origin_allowed(self.headers.get("Origin")):
                self._discard_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Ursprunget är inte tillåtet."})
                return False
            if public or self._has_token():
                return True
            self._discard_body()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "Saknar eller har fel token. Skicka 'Authorization: Bearer <token>' (se 'ctxkb token')."},
            )
            return False

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY_BYTES:
                self.close_connection = True
                raise ValueError(f"För stor förfrågan ({length} byte, max {MAX_BODY_BYTES}).")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_OPTIONS(self) -> None:
            if not origin_allowed(self.headers.get("Origin")):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Ursprunget är inte tillåtet."})
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self._cors_headers()
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)

            if not self._guard(public=(path == "/health")):
                return
            try:
                with lock:
                    if path == "/health":
                        payload: Dict[str, Any] = {"status": "healthy"}
                        if self._has_token():
                            payload["registry"] = engine.registry.to_dict()
                        self._send_json(200, payload)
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

            if not self._guard():
                return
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

                    elif path == "/dwell":
                        self._send_json(200, engine.record_dwell(str(body.get("url", "")), float(body.get("seconds", 0))))

                    elif path == "/shell":
                        results = engine.shell_command(
                            str(body.get("command", "")),
                            cwd=body.get("cwd"),
                            exit_code=int(body.get("exit_code", 0) or 0),
                            shell=str(body.get("shell", "powershell")),
                        )
                        self._send_json(200, {"events": [r.to_dict() for r in results]})

                    elif path == "/note":
                        result = engine.note(
                            str(body.get("kind", "note")),
                            str(body.get("text", "")),
                            workspace=body.get("workspace"),
                            actor=str(body.get("actor", "user")),
                            tags=list(body.get("tags", [])),
                        )
                        self._send_json(200, result.to_dict())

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
                        if body.get("text"):
                            deleted = engine.purge_text(str(body["text"]))["events"]
                        else:
                            deleted = engine.purge_matching_policy()
                        self._send_json(200, {"purged_events": deleted, "report": engine.last_purge_report})

                    elif path == "/kb/delete":
                        report = engine.delete_card(str(body["canonical_key"]))
                        self._send_json(200 if report["nodes"] == 1 else 404, {"deleted": report["nodes"] == 1, "report": report})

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
