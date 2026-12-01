# -*- coding: utf-8 -*-
"""
ContextKB Configuration Management (inspirerad av SIE-X core/config.py).

Typad, miljö- och fildriven konfiguration med singleton-mönster.
Miljövariabler använder prefixet ``CTXKB_``, t.ex.:
    CTXKB_DATA_DIR=~/.context_kb
    CTXKB_PRESENT_WINDOW_MINUTES=25
    CTXKB_DEFAULT_TOKEN_BUDGET=1600
    CTXKB_API_PORT=8765
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

try:
    from pydantic_settings import BaseSettings

    _USE_PYDANTIC_SETTINGS = True
except ImportError:  # pragma: no cover
    BaseSettings = BaseModel  # type: ignore[misc, assignment]
    _USE_PYDANTIC_SETTINGS = False

logger = logging.getLogger(__name__)


def _default_data_dir() -> str:
    return str(Path.home() / ".context_kb")


class ContextEngineConfig(BaseSettings):
    """Fullständig typad konfiguration för ContextKB."""

    environment: str = "development"
    data_dir: str = Field(default_factory=_default_data_dir)
    db_path: Optional[str] = None
    memory_dir: Optional[str] = None
    custom_modes_path: Optional[str] = None

    # Lokal HTTP-brygga för Chrome-extension, IDE-snippets & UI
    api_host: str = "127.0.0.1"
    api_port: int = 8765
    # Kommaseparerade ursprung som får anropa API:t från en webbläsare. Tomt = enbart webbläsartillägg.
    api_allowed_origins: str = ""

    # Presens-kontext (rullande fönster — aldrig hela dagsloggen)
    present_window_minutes: int = 30
    episode_gap_seconds: int = 180
    max_events_per_episode: int = 40
    dedup_window_seconds: float = 4.0
    max_shard_tokens: int = 4000

    # Tokenbudget & beräkning
    default_token_budget: int = 1600
    chars_per_token_estimate: float = 3.8

    # Kunskapsbasens livscykel & användbarhetströsklar
    active_threshold: float = 0.35
    canonical_threshold: float = 0.55
    evergreen_threshold: float = 0.72
    decay_half_life_days: float = 14.0
    raw_event_retention_days: int = 14
    # Livslängd för övriga lager (docs/FORSLAG.md avsnitt 5). Brusepisoder följer raw_event_retention_days.
    episode_retention_days: int = 90
    resolved_debt_retention_days: int = 90
    # Vistelsetid: från så här många sekunder räknas en sida som läst. Ett enskilt besök räknas högst max.
    read_dwell_seconds: int = 180
    max_dwell_seconds: int = 1800
    # Ett verktyg i terminalen får ett eget kort efter så här många användningar.
    tool_card_after_uses: int = 5
    # En session är ett sammanhängande arbetspass. Efter så här lång tystnad börjar en ny.
    session_gap_minutes: int = 30
    # Hur ofta tjänsten (watch) kör underhållet: centralitet, poäng, livslängd och minnesfiler.
    maintenance_interval_minutes: int = 60

    # Kommunikationsskuld (10–15 %-regeln & handoff-grindar)
    assumed_foreign_agent_read_ratio: float = 0.15
    debt_warn_threshold: float = 0.30
    debt_block_threshold: float = 0.60

    # Integritet & säkerhet
    drop_incognito_by_default: bool = True
    redact_secrets_by_default: bool = True

    # Valfri SIE-X-brygga
    enable_siex_bridge: bool = True

    if _USE_PYDANTIC_SETTINGS:
        model_config = {  # type: ignore[misc]
            "env_prefix": "CTXKB_",
            "env_file": ".env",
            "env_file_encoding": "utf-8",
            "case_sensitive": False,
            "extra": "ignore",
        }

    def allowed_origins(self) -> list[str]:
        return [o.strip() for o in self.api_allowed_origins.split(",") if o.strip()]

    def resolved_db_path(self) -> str:
        if self.db_path:
            return self.db_path
        return str(Path(self.data_dir) / "context_kb.sqlite3")

    def resolved_memory_dir(self) -> str:
        if self.memory_dir:
            return self.memory_dir
        return str(Path(self.data_dir) / "memory")

    @field_validator("environment")
    @classmethod
    def _validate_env(cls, v: str) -> str:
        allowed = {"development", "staging", "production"}
        low = v.lower()
        if low not in allowed:
            raise ValueError(f"environment måste vara en av {sorted(allowed)}, fick {v!r}")
        return low

    @field_validator("present_window_minutes")
    @classmethod
    def _validate_window(cls, v: int) -> int:
        if not (1 <= v <= 240):
            raise ValueError("present_window_minutes måste vara mellan 1 och 240")
        return v

    @field_validator("default_token_budget")
    @classmethod
    def _validate_budget(cls, v: int) -> int:
        if v < 200:
            raise ValueError("default_token_budget måste vara minst 200")
        return v

    @field_validator("assumed_foreign_agent_read_ratio")
    @classmethod
    def _validate_read_ratio(cls, v: float) -> float:
        if not (0.01 <= v <= 1.0):
            raise ValueError("assumed_foreign_agent_read_ratio måste ligga i (0.01, 1.0]")
        return v


def _load_from_env(config_file: Optional[str] = None) -> ContextEngineConfig:
    data: dict[str, Any] = {}
    if config_file and Path(config_file).exists():
        data.update(json.loads(Path(config_file).read_text(encoding="utf-8")))

    prefix = "CTXKB_"
    field_defaults = {
        name: info.default
        for name, info in ContextEngineConfig.model_fields.items()
    }
    for key, default in field_defaults.items():
        raw = os.environ.get(prefix + key.upper())
        if raw is None:
            continue
        if isinstance(default, bool):
            data[key] = raw.strip().lower() in {"1", "true", "yes", "on"}
        elif isinstance(default, int):
            data[key] = int(raw)
        elif isinstance(default, float):
            data[key] = float(raw)
        else:
            data[key] = raw

    return ContextEngineConfig(**data)


_config_instance: Optional[ContextEngineConfig] = None


def get_config(config_file: Optional[str] = None) -> ContextEngineConfig:
    """Returnera global ContextEngineConfig-singleton."""
    global _config_instance
    if _config_instance is None:
        if _USE_PYDANTIC_SETTINGS and not config_file:
            _config_instance = ContextEngineConfig()
        else:
            _config_instance = _load_from_env(config_file=config_file)
    return _config_instance


def reset_config() -> None:
    """Nollställ cachad konfiguration (användbart i tester)."""
    global _config_instance
    _config_instance = None
