# -*- coding: utf-8 -*-
"""
Centralt ServiceRegistry med protokollkontroll, hälsokontroll & introspektion
(inspirerad av SIE-X core/registry.py).
"""

from __future__ import annotations

from typing import Any, Dict

from .contracts import KnowledgeStoreProtocol, ModeAssemblerProtocol, check_compliance


class ContextServiceRegistry:
    def __init__(self) -> None:
        self._components: Dict[type, Dict[str, Any]] = {}
        self._modes: Dict[str, ModeAssemblerProtocol] = {}

    def register_component(self, protocol: type, name: str, instance: Any) -> None:
        compliant, missing = check_compliance(instance, protocol)
        if not compliant:
            raise TypeError(f"{name!r} uppfyller inte {protocol.__name__} (saknar: {missing})")
        self._components.setdefault(protocol, {})[name] = instance

    def register_mode(self, mode: ModeAssemblerProtocol) -> None:
        compliant, missing = check_compliance(mode, ModeAssemblerProtocol)
        if not compliant:
            raise TypeError(f"Mode {mode!r} uppfyller inte ModeAssemblerProtocol (saknar: {missing})")
        self._modes[mode.name] = mode

    def get_mode(self, name: str) -> ModeAssemblerProtocol:
        if name not in self._modes:
            avail = ", ".join(sorted(self._modes.keys()))
            raise KeyError(f"Okänt läge {name!r}. Tillgängliga: {avail}")
        return self._modes[name]

    def list_modes(self) -> Dict[str, str]:
        return {name: mode.description for name, mode in sorted(self._modes.items())}

    def health_check(self) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        for proto, bucket in self._components.items():
            for name, comp in bucket.items():
                compliant, missing = check_compliance(comp, proto)
                status = "healthy" if compliant else "degraded"
                detail = "ok" if compliant else f"saknar: {missing}"
                if proto is KnowledgeStoreProtocol and compliant:
                    try:
                        comp.get_recent_episodes(minutes=1)
                    except Exception as exc:
                        status, detail = "degraded", f"db-probe fel: {exc}"
                results[name] = {"protocol": proto.__name__, "status": status, "detail": detail}
        results["modes"] = {
            "protocol": "ModeAssemblerProtocol",
            "status": "healthy" if self._modes else "degraded",
            "detail": f"{len(self._modes)} lägen registrerade",
        }
        return results

    def describe(self) -> str:
        lines = ["# ContextKB ServiceRegistry", "\nKomponenter:"]
        for proto, bucket in self._components.items():
            lines.append(f"  {proto.__name__}: {', '.join(sorted(bucket.keys()))}")
        lines.append(f"\nLägen ({len(self._modes)}):")
        for name, desc in self.list_modes().items():
            lines.append(f"  - {name:<26}: {desc}")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "components": {p.__name__: sorted(b.keys()) for p, b in self._components.items()},
            "modes": self.list_modes(),
            "health": self.health_check(),
        }
