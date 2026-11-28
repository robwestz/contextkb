# -*- coding: utf-8 -*-
"""
Pluggbara Protocol-kontrakt för ContextKB (inspirerad av SIE-X core/contracts.py).

Regler:
- Endast typing.Protocol med @runtime_checkable (inget arvskrav).
- check_compliance() validerar gränssnitt vid registrering och hälsokontroll.
"""

from __future__ import annotations

import inspect
from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable


@runtime_checkable
class CollectorProtocol(Protocol):
    """Valfri insamlare av råa kontexthändelser (OS-hook, Chrome-extension, Git-watcher)."""

    name: str

    def poll(self) -> List[Any]: ...


@runtime_checkable
class KnowledgeStoreProtocol(Protocol):
    """Lagringskontrakt för kontextdatabasen."""

    def save_event(self, event: Any) -> None: ...
    def upsert_episode(self, episode: Any) -> None: ...
    def upsert_node(self, node: Any) -> None: ...
    def upsert_edge(self, edge: Any) -> None: ...
    def save_comm_debt(self, record: Any) -> None: ...
    def get_recent_episodes(self, minutes: int, session_id: Optional[str] = None) -> List[Any]: ...
    def search_nodes(self, query: str, limit: int = 8) -> List[Any]: ...


@runtime_checkable
class ContextBlockProtocol(Protocol):
    """Återanvändbar kontextbyggsten för komponerbara användningssätt."""

    block_id: str
    priority: int

    def build(self, store: Any, query: str, params: Dict[str, Any]) -> Optional[Any]: ...


@runtime_checkable
class ModeAssemblerProtocol(Protocol):
    """Kontrakt för ett komplett användningssätt (Mode) ovanpå kontextmotorn."""

    name: str
    description: str

    def assemble(
        self,
        store: Any,
        query: str = "",
        token_budget: Optional[int] = None,
        **params: Any,
    ) -> Any: ...


@runtime_checkable
class ExtractorProtocol(Protocol):
    """Kompatibelt med SIE-X SimpleSemanticEngine / SemanticIntelligenceEngine."""

    def extract(self, text: str, top_k: int = 10) -> list: ...


def check_compliance(obj: Any, protocol: type) -> Tuple[bool, List[str]]:
    """Verifiera om en klass eller instans uppfyller samtliga medlemmar i ett Protocol."""
    skip = frozenset({
        "__abstractmethods__",
        "__annotations__",
        "__class__",
        "__dict__",
        "__doc__",
        "__init__",
        "__module__",
        "__weakref__",
        "_is_protocol",
        "_is_runtime_protocol",
        "__protocol_attrs__",
        "__callable_proto_members_only__",
    })
    members = {name for name in vars(protocol) if not name.startswith("_") and name not in skip}
    proto_attrs = getattr(protocol, "__protocol_attrs__", None)
    if proto_attrs:
        members |= set(proto_attrs)

    target = obj if inspect.isclass(obj) else type(obj)
    missing = [m for m in sorted(members) if not (hasattr(obj, m) or hasattr(target, m))]
    return len(missing) == 0, missing
