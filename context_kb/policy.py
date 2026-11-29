# -*- coding: utf-8 -*-
"""
Deterministisk fångst- och integritetspolicy för ContextKB.

Grindens tre löften (M1 i docs/FORSLAG.md):
  1. ``CapturePolicy.evaluate()`` kastar aldrig. En regel som inte går att tolka ger avslag.
  2. ``CapturePolicy.redact_event()`` maskerar samtliga fält som lagras: innehåll, titel, URL,
     arbetsyta, profil, taggar och metadata.
  3. Regler valideras innan de sparas (``CaptureRule.validate_patterns()``).
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit, urlunsplit

from pydantic import BaseModel, Field

from .models import ContextSourceType, PolicyDecision, RawContextEvent, RuleAction


_PATTERN_FIELDS = ("app_pattern", "profile_pattern", "title_pattern", "url_pattern", "workspace_pattern")

# Inbyggda maskeringsmönster. Gäller alltid och i den här ordningen; policyns egna
# ``redaction_patterns`` läggs till efteråt.
BUILTIN_REDACTION_PATTERNS: Dict[str, str] = {
    "private_key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    "bearer_token": r"Bearer\s+[A-Za-z0-9\-._~+/]+=*",
    "jwt": r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}",
    "userinfo": r"(?<=://)[^/\s:@\[\]]+:[^/\s@]+(?=@)",
    "api_key": (
        r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_\-]{16,}"
        r"|\bgh[pousr]_[A-Za-z0-9]{20,}"
        r"|\bgithub_pat_[A-Za-z0-9_]{20,}"
        r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
        r"|\bAKIA[0-9A-Z]{16}\b"
        r"|\bAIza[A-Za-z0-9_\-]{20,}"
    ),
    # Hoppar över värden som redan är maskerade, så att parameternamnet i en URL står kvar.
    "secret_assignment": (
        r"(?i)(password|passwd|pwd|secret|api[_-]?key|access[_-]?key|token)\s*[:=]\s*['\"]?"
        r"(?!\[REDACTED:)[^\s'\"&]{4,}"
    ),
}

# Standardmönstren från v1. En lagrad policy som bara innehåller dem nollställs vid uppgradering,
# eftersom de inbyggda mönstren ovan har tagit över.
_LEGACY_REDACTION_PATTERNS: Dict[str, str] = {
    "bearer_token": r"Bearer\s+[A-Za-z0-9\-._~+/]+=*",
    "api_key": r"\b(sk|pk|ghp|gho|AIza)[A-Za-z0-9_\-]{16,}\b",
    "secret_assignment": r"(?i)(password|passwd|secret|api_key|token)\s*[:=]\s*['\"]?[^\s'\"&]{4,}",
}
_LEGACY_SENSITIVE_RULE_ID = "rule_sensitive_apps_and_banks"

_SENSITIVE_PARAM_RE = re.compile(
    r"(?i)^(?:.*[_\-.])?(?:token|secret|password|passwd|pwd|apikey|key|sig|signature|auth|authorization|"
    r"code|session|sessionid|sid|jwt|credential|credentials|otp|pin)$"
)
_OPAQUE_CHARS_RE = re.compile(r"^[A-Za-z0-9_\-+/=%.~]+$")


def _is_opaque_value(value: str) -> bool:
    """Lång, slumpliknande parameter (signerad URL, sessionsnyckel)."""
    if len(value) < 40 or not _OPAQUE_CHARS_RE.match(value):
        return False
    digits = sum(ch.isdigit() for ch in value)
    letters = sum(ch.isalpha() for ch in value)
    return digits >= 6 and letters >= 6


def _redact_pairs(raw: str, hits: List[str]) -> str:
    """Maskera känsliga värden i en query- eller fragmentsträng utan att röra övriga par."""
    out: List[str] = []
    for item in raw.split("&"):
        key, sep, value = item.partition("=")
        if sep and value:
            if _SENSITIVE_PARAM_RE.match(unquote(key)):
                out.append(f"{key}=[REDACTED:url_param]")
                hits.append("url_param")
                continue
            if _is_opaque_value(value):
                out.append(f"{key}=[REDACTED:url_opaque]")
                hits.append("url_opaque")
                continue
        out.append(item)
    return "&".join(out)


def redact_url(url: str) -> Tuple[str, List[str]]:
    """Maskera inloggningsuppgifter och känsliga parametrar i en URL. Strukturen i övrigt behålls."""
    hits: List[str] = []
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[REDACTED:unparsable_url]", ["unparsable_url"]

    netloc = parts.netloc
    if "@" in netloc:
        netloc = "[REDACTED:userinfo]@" + netloc.rsplit("@", 1)[1]
        hits.append("userinfo")
    query = _redact_pairs(parts.query, hits) if parts.query else parts.query
    fragment = _redact_pairs(parts.fragment, hits) if "=" in parts.fragment else parts.fragment
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment)), hits


class CaptureRule(BaseModel):
    """Granulär, prioriterad regel som kan slås på/av live."""

    rule_id: str = Field(default_factory=lambda: f"rule_{uuid.uuid4().hex[:8]}")
    name: str = Field(..., min_length=1)
    description: str = ""
    action: RuleAction = RuleAction.EXCLUDE
    enabled: bool = True
    priority: int = Field(default=50, ge=0, le=1000)

    # Matchningsvillkor (None = valfritt; flera satta villkor kräver AND)
    source_types: Optional[List[ContextSourceType]] = None
    app_pattern: Optional[str] = None
    profile_pattern: Optional[str] = None
    title_pattern: Optional[str] = None
    url_pattern: Optional[str] = None
    is_incognito: Optional[bool] = None
    workspace_pattern: Optional[str] = None

    def validate_patterns(self) -> List[str]:
        """Returnera en lista med fel för mönster som inte går att kompilera (tom = giltig regel)."""
        errors: List[str] = []
        for field_name in _PATTERN_FIELDS:
            pattern = getattr(self, field_name)
            if pattern:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    errors.append(f"{field_name}: {exc}")
        return errors

    def matches(self, event: RawContextEvent) -> bool:
        if not self.enabled:
            return False
        if self.source_types is not None and event.source_type not in self.source_types:
            return False
        if self.is_incognito is not None and event.is_incognito != self.is_incognito:
            return False
        if self.app_pattern and not re.search(self.app_pattern, event.app_name, re.IGNORECASE):
            return False
        if self.profile_pattern and not re.search(self.profile_pattern, event.profile_name or "", re.IGNORECASE):
            return False
        if self.title_pattern and not re.search(self.title_pattern, event.window_title or "", re.IGNORECASE):
            return False
        if self.url_pattern and not re.search(self.url_pattern, event.url or "", re.IGNORECASE):
            return False
        if self.workspace_pattern and not re.search(self.workspace_pattern, event.workspace or "", re.IGNORECASE):
            return False
        return True


def _default_rules(drop_incognito: bool = True, sensitive_enabled: bool = True) -> List[CaptureRule]:
    return [
        CaptureRule(
            rule_id="rule_chrome_canary_incognito",
            name="Exkludera Chrome Canary Inkognito",
            description="Dokumentera aldrig flikar eller sökningar i Chrome Canarys inkognitoläge.",
            action=RuleAction.EXCLUDE,
            enabled=drop_incognito,
            priority=10,
            source_types=[ContextSourceType.BROWSER],
            app_pattern=r"chrome[\s_-]*canary",
            is_incognito=True,
        ),
        CaptureRule(
            rule_id="rule_sensitive_apps",
            name="Exkludera lösenordshanterare och BankID (app)",
            description="Blockerar händelser från appar som hanterar lösenord eller legitimering.",
            action=RuleAction.EXCLUDE,
            enabled=sensitive_enabled,
            priority=14,
            app_pattern=r"^(1password|bitwarden|keepass(xc)?|lastpass|dashlane|bankid|authy)$",
        ),
        CaptureRule(
            rule_id="rule_sensitive_titles",
            name="Exkludera lösenordshanterare och bank (fönstertitel)",
            description="Blockerar fönster vars titel nämner lösenordshanterare, BankID eller en bank som helt ord.",
            action=RuleAction.EXCLUDE,
            enabled=sensitive_enabled,
            priority=15,
            title_pattern=(
                r"\b(1password|bitwarden|keepass(xc)?|lastpass|dashlane|bankid|swedbank|handelsbanken|seb|"
                r"nordea|avanza|nordnet|danske\s+bank|ica\s+banken|skandiabanken|sbab)\b"
            ),
        ),
        CaptureRule(
            rule_id="rule_sensitive_domains",
            name="Exkludera lösenordshanterare och bank (domän)",
            description="Blockerar sidor på bankers och lösenordshanterares domäner oavsett fönstertitel.",
            action=RuleAction.EXCLUDE,
            enabled=sensitive_enabled,
            priority=16,
            url_pattern=(
                r"(?:^|[/@.])(?:swedbank|handelsbanken|seb|nordea|avanza|nordnet|danskebank|lansforsakringar|"
                r"icabanken|skandia|sbab|bankid|1password|bitwarden|lastpass|dashlane)\.(?:se|com|eu)(?:[:/?#]|$)"
            ),
        ),
        CaptureRule(
            rule_id="rule_all_incognito",
            name="Exkludera alla inkognito/privatfönster",
            description="Global blockering för alla privata webbläsarfönster.",
            action=RuleAction.EXCLUDE,
            enabled=drop_incognito,
            priority=20,
            source_types=[ContextSourceType.BROWSER],
            is_incognito=True,
        ),
    ]


class CapturePolicy(BaseModel):
    """
    Samlad policy för vad som dokumenteras.

    Evalueringsordning är strikt deterministisk:
      1. Källnivå (enabled_sources[source_type])
      2. Regler sorterade på (priority ASC, rule_id ASC)
      3. default_action

    Ett fel i en aktiv regel ger avslag för händelsen (``rule_error:<rule_id>``).
    """

    default_action: RuleAction = RuleAction.INCLUDE
    enabled_sources: Dict[ContextSourceType, bool] = Field(
        default_factory=lambda: {src: True for src in ContextSourceType}
    )
    rules: List[CaptureRule] = Field(default_factory=list)
    # Egna mönster utöver BUILTIN_REDACTION_PATTERNS.
    redaction_patterns: Dict[str, str] = Field(default_factory=dict)

    @classmethod
    def default_policy(cls, drop_incognito: bool = True) -> "CapturePolicy":
        """Rekommenderad startpolicy med tydliga regler klara för UI-toggles."""
        return cls(rules=_default_rules(drop_incognito=drop_incognito))

    def upgrade_defaults(self) -> bool:
        """
        Lyft en lagrad v1-policy till dagens standard. Returnerar True om något ändrades.

        - Den gamla samlingsregeln (delsträngsmatchning på fönstertitel) ersätts av tre regler
          för app, titel och domän. Regelns av/på-läge följer med.
        - Lagrade standardmönster för maskering nollställs; de inbyggda gäller alltid.
        """
        changed = False
        legacy = [r for r in self.rules if r.rule_id == _LEGACY_SENSITIVE_RULE_ID]
        if legacy:
            enabled = legacy[0].enabled
            existing = {r.rule_id for r in self.rules}
            self.rules = [r for r in self.rules if r.rule_id != _LEGACY_SENSITIVE_RULE_ID]
            for rule in _default_rules(sensitive_enabled=enabled):
                if rule.rule_id.startswith("rule_sensitive_") and rule.rule_id not in existing:
                    self.rules.append(rule)
            changed = True
        if self.redaction_patterns == _LEGACY_REDACTION_PATTERNS:
            self.redaction_patterns = {}
            changed = True
        return changed

    def validate_patterns(self) -> List[str]:
        """Fel i policyns egna maskeringsmönster (tom lista = giltiga)."""
        errors: List[str] = []
        for label, pattern in self.redaction_patterns.items():
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"redaction_patterns[{label}]: {exc}")
        return errors

    def evaluate(self, event: RawContextEvent) -> PolicyDecision:
        """Evaluera en händelse deterministiskt. Kastar aldrig: fel i en regel ger avslag."""
        if not self.enabled_sources.get(event.source_type, True):
            return PolicyDecision(
                allowed=False,
                action=RuleAction.EXCLUDE,
                matched_rule_id=f"source_disabled:{event.source_type.value}",
                reason=f"Datakällan '{event.source_type.value}' är avstängd i policyn.",
            )

        for rule in sorted(self.rules, key=lambda r: (r.priority, r.rule_id)):
            try:
                matched = rule.matches(event)
            except Exception as exc:  # noqa: BLE001 - grinden stänger vid varje fel
                return PolicyDecision(
                    allowed=False,
                    action=RuleAction.EXCLUDE,
                    matched_rule_id=f"rule_error:{rule.rule_id}",
                    reason=(
                        f"Regel '{rule.name}' ({rule.rule_id}) kunde inte tolkas ({type(exc).__name__}: {exc}). "
                        "Händelsen avvisas tills regeln rättas eller stängs av."
                    ),
                )
            if not matched:
                continue
            if rule.action == RuleAction.EXCLUDE:
                return PolicyDecision(
                    allowed=False,
                    action=RuleAction.EXCLUDE,
                    matched_rule_id=rule.rule_id,
                    reason=f"Blockerad av regel '{rule.name}' ({rule.rule_id}).",
                )
            if rule.action == RuleAction.INCLUDE:
                return PolicyDecision(
                    allowed=True,
                    action=RuleAction.INCLUDE,
                    matched_rule_id=rule.rule_id,
                    reason=f"Explicit tillåten av regel '{rule.name}' ({rule.rule_id}).",
                )
            if rule.action == RuleAction.REDACT_ONLY:
                return PolicyDecision(
                    allowed=True,
                    action=RuleAction.REDACT_ONLY,
                    matched_rule_id=rule.rule_id,
                    reason=f"Tillåten med tvångsmaskering av regel '{rule.name}' ({rule.rule_id}).",
                )

        allowed = self.default_action != RuleAction.EXCLUDE
        return PolicyDecision(
            allowed=allowed,
            action=self.default_action,
            matched_rule_id="default_policy",
            reason="Standardpolicy tillämpad.",
        )

    # -- Maskering --

    def _all_patterns(self) -> List[Tuple[str, str]]:
        merged = dict(BUILTIN_REDACTION_PATTERNS)
        for label, pattern in self.redaction_patterns.items():
            if label not in merged or merged[label] != pattern:
                merged[label if label not in merged else f"custom_{label}"] = pattern
        return list(merged.items())

    def redact_text(self, text: str) -> Tuple[str, List[str]]:
        if not text:
            return text, []
        out = text
        hits: List[str] = []
        for label, pattern in self._all_patterns():
            replaced, count = re.subn(pattern, f"[REDACTED:{label}]", out)
            if count > 0:
                out = replaced
                hits.append(label)
        return out, hits

    def redact_url(self, url: str) -> Tuple[str, List[str]]:
        if not url:
            return url, []
        cleaned, hits = redact_url(url)
        cleaned, text_hits = self.redact_text(cleaned)
        return cleaned, hits + text_hits

    def _redact_value(self, value: Any, hits: List[str]) -> Any:
        if isinstance(value, str):
            cleaned, found = self.redact_text(value)
            hits.extend(found)
            return cleaned
        if isinstance(value, dict):
            out: Dict[Any, Any] = {}
            for key, item in value.items():
                if isinstance(key, str) and isinstance(item, str) and item and _SENSITIVE_PARAM_RE.match(key):
                    out[key] = "[REDACTED:metadata_secret]"
                    hits.append("metadata_secret")
                else:
                    out[key] = self._redact_value(item, hits)
            return out
        if isinstance(value, (list, tuple)):
            return [self._redact_value(item, hits) for item in value]
        return value

    def redact_event(self, event: RawContextEvent) -> List[str]:
        """Maskera alla lagrade fält på plats. Returnerar sorterad lista över träffade mönster."""
        hits: List[str] = []
        event.content = self._redact_value(event.content, hits)
        event.window_title = self._redact_value(event.window_title, hits)
        if event.url:
            event.url, url_hits = self.redact_url(event.url)
            hits.extend(url_hits)
        if event.workspace:
            event.workspace = self._redact_value(event.workspace, hits)
        if event.profile_name:
            event.profile_name = self._redact_value(event.profile_name, hits)
        event.tags = [self._redact_value(tag, hits) for tag in event.tags]
        event.metadata = self._redact_value(event.metadata, hits)
        return sorted(set(hits))

    # -- Regelhantering --

    def set_rule_enabled(self, rule_id: str, enabled: bool) -> bool:
        for rule in self.rules:
            if rule.rule_id == rule_id:
                rule.enabled = enabled
                return True
        return False

    def upsert_rule(self, rule: CaptureRule) -> None:
        errors = rule.validate_patterns()
        if errors:
            raise ValueError(f"Regeln {rule.rule_id!r} har ogiltiga mönster: {'; '.join(errors)}")
        self.rules = [r for r in self.rules if r.rule_id != rule.rule_id]
        self.rules.append(rule)

    def remove_rule(self, rule_id: str) -> bool:
        before = len(self.rules)
        self.rules = [r for r in self.rules if r.rule_id != rule_id]
        return len(self.rules) < before

    def set_source_enabled(self, source_type: ContextSourceType, enabled: bool) -> None:
        self.enabled_sources[source_type] = enabled

    def to_ui_schema(self) -> Dict[str, Any]:
        """JSON-struktur färdig att binda direkt till toggles i ett UI."""
        return {
            "default_action": self.default_action.value,
            "sources": [
                {"source_type": src.value, "enabled": enabled}
                for src, enabled in self.enabled_sources.items()
            ],
            "rules": [
                {**r.model_dump(mode="json"), "pattern_errors": r.validate_patterns()}
                for r in sorted(self.rules, key=lambda x: (x.priority, x.rule_id))
            ],
            "redaction_labels": [label for label, _ in self._all_patterns()],
        }
