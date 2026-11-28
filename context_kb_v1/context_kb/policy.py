# -*- coding: utf-8 -*-
"""
Deterministisk fångst- och integritetspolicy för ContextKB.

Styr exakt vad i stream-of-consciousness-flödet som dokumenteras, maskeras eller
blockeras — redo för både CLI, HTTP-API och ett framtida UI med toggles.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from .models import ContextSourceType, PolicyDecision, RawContextEvent, RuleAction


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


class CapturePolicy(BaseModel):
    """
    Samlad policy för vad som dokumenteras.

    Evalueringsordning är strikt deterministisk:
      1. Källnivå (enabled_sources[source_type])
      2. Regler sorterade på (priority ASC, rule_id ASC)
      3. default_action
    """

    default_action: RuleAction = RuleAction.INCLUDE
    enabled_sources: Dict[ContextSourceType, bool] = Field(
        default_factory=lambda: {src: True for src in ContextSourceType}
    )
    rules: List[CaptureRule] = Field(default_factory=list)
    redaction_patterns: Dict[str, str] = Field(
        default_factory=lambda: {
            "bearer_token": r"Bearer\s+[A-Za-z0-9\-._~+/]+=*",
            "api_key": r"\b(sk|pk|ghp|gho|AIza)[A-Za-z0-9_\-]{16,}\b",
            "secret_assignment": r"(?i)(password|passwd|secret|api_key|token)\s*[:=]\s*['\"]?[^\s'\"&]{4,}",
        }
    )

    @classmethod
    def default_policy(cls, drop_incognito: bool = True) -> "CapturePolicy":
        """Rekommenderad startpolicy med tydliga regler klara för UI-toggles."""
        return cls(
            rules=[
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
                    rule_id="rule_sensitive_apps_and_banks",
                    name="Exkludera lösenordshanterare & bank",
                    description="Blockerar Bitwarden, 1Password, KeePass, BankID och nätbanker.",
                    action=RuleAction.EXCLUDE,
                    enabled=True,
                    priority=15,
                    title_pattern=r"(1password|bitwarden|keepass|bankid|swedbank|handelsbanken|seb|nordea|avanza)",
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
        )

    def evaluate(self, event: RawContextEvent) -> PolicyDecision:
        """Evaluera en händelse deterministiskt och returnera fullständigt beslut."""
        if not self.enabled_sources.get(event.source_type, True):
            return PolicyDecision(
                allowed=False,
                action=RuleAction.EXCLUDE,
                matched_rule_id=f"source_disabled:{event.source_type.value}",
                reason=f"Datakällan '{event.source_type.value}' är avstängd i policyn.",
            )

        for rule in sorted(self.rules, key=lambda r: (r.priority, r.rule_id)):
            if rule.matches(event):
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

    def redact_text(self, text: str) -> Tuple[str, List[str]]:
        if not text:
            return text, []
        out = text
        hits: List[str] = []
        for label, pattern in self.redaction_patterns.items():
            replaced, count = re.subn(pattern, f"[REDACTED:{label}]", out)
            if count > 0:
                out = replaced
                hits.append(label)
        return out, hits

    def set_rule_enabled(self, rule_id: str, enabled: bool) -> bool:
        for rule in self.rules:
            if rule.rule_id == rule_id:
                rule.enabled = enabled
                return True
        return False

    def upsert_rule(self, rule: CaptureRule) -> None:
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
                r.model_dump(mode="json")
                for r in sorted(self.rules, key=lambda x: (x.priority, x.rule_id))
            ],
            "redaction_labels": list(self.redaction_patterns.keys()),
        }
