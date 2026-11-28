# -*- coding: utf-8 -*-
"""
Produktionsnära, beroendefri felhantering och retry-mekanik (inspirerad av SIE-X resilience.py).
"""

from __future__ import annotations

import functools
import logging
import sqlite3
import time
from enum import Enum
from typing import Any, Callable, Dict, Optional, TypeVar

logger = logging.getLogger(__name__)
T = TypeVar("T")


class ErrorSeverity(Enum):
    """Felklassificering för deterministisk återhämtning."""

    TRANSIENT = "transient"      # Kortvarigt DB-lås -> försök igen direkt
    RECOVERABLE = "recoverable"  # I/O eller nätverksfel -> exponentiell backoff
    DEGRADED = "degraded"        # Degradera till enklare fallback
    CRITICAL = "critical"        # Validerings-/programmeringsfel -> kasta direkt


class ResilienceGuard:
    """Lättviktigt retry- och degraderingsskydd för synkrona operationer."""

    ERROR_MAP: Dict[type, ErrorSeverity] = {
        sqlite3.OperationalError: ErrorSeverity.TRANSIENT,
        TimeoutError: ErrorSeverity.RECOVERABLE,
        ConnectionError: ErrorSeverity.RECOVERABLE,
        MemoryError: ErrorSeverity.DEGRADED,
        ValueError: ErrorSeverity.CRITICAL,
        TypeError: ErrorSeverity.CRITICAL,
    }

    @classmethod
    def classify(cls, exc: Exception) -> ErrorSeverity:
        for err_type, severity in cls.ERROR_MAP.items():
            if isinstance(exc, err_type):
                return severity
        return ErrorSeverity.RECOVERABLE

    @classmethod
    def retry_sync(
        cls,
        max_tries: int = 3,
        base_delay: float = 0.04,
        fallback: Optional[Callable[..., Any]] = None,
    ) -> Callable[[Callable[..., T]], Callable[..., T]]:
        """Dekorator med exponentiell backoff och kontrollerad degradering."""

        def decorator(func: Callable[..., T]) -> Callable[..., T]:
            @functools.wraps(func)
            def wrapper(*args: Any, **kwargs: Any) -> T:
                last_exc: Optional[Exception] = None
                for attempt in range(1, max_tries + 1):
                    try:
                        return func(*args, **kwargs)
                    except Exception as exc:
                        last_exc = exc
                        severity = cls.classify(exc)
                        if severity == ErrorSeverity.CRITICAL:
                            raise
                        if severity == ErrorSeverity.DEGRADED and fallback is not None:
                            logger.warning("Degraderat läge i %s, kör fallback: %s", func.__name__, exc)
                            return fallback(*args, **kwargs)
                        if attempt < max_tries:
                            time.sleep(base_delay * (2 ** (attempt - 1)))
                if fallback is not None:
                    logger.warning("Försök slut i %s, kör fallback: %s", func.__name__, last_exc)
                    return fallback(*args, **kwargs)
                assert last_exc is not None
                raise last_exc

            return wrapper

        return decorator
