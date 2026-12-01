# -*- coding: utf-8 -*-
"""
Lokala, tokenbegränsade minnesfiler på disk.

Håller kontexten fysiskt överskådlig och tokeneffektiv:
  - ``present_context.md``: enbart det rullande presens-fönstret (rubricerat)
  - ``evergreen_kb.md``: destillerad översikt över dina CANONICAL/EVERGREEN-noder
  - ``shards/YYYY-MM-DD_shard_NNN.jsonl``: automatiskt roterande shards (max_shard_tokens)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional, Sequence

from .models import Episode, KnowledgeNode, RawContextEvent, estimate_tokens, utc_now


class MemoryFileManager:
    def __init__(self, memory_dir: Optional[str], max_shard_tokens: int = 4000) -> None:
        self.base_dir: Optional[Path] = Path(memory_dir) if memory_dir else None
        self.max_shard_tokens = max_shard_tokens
        # Aktuell shard per datum: (fil, uppskattade tokens, löpnummer). Sparar en mappgenomsökning per händelse.
        self._shard_state: dict = {}
        if self.base_dir is not None:
            (self.base_dir / "shards").mkdir(parents=True, exist_ok=True)

    @property
    def enabled(self) -> bool:
        return self.base_dir is not None

    @staticmethod
    def _atomic_write(target: Path, text: str) -> None:
        """Skriv till en tillfällig fil och byt namn, så att en läsare aldrig ser en halv fil."""
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)

    def remove_events_from_shards(self, event_ids: Sequence[str]) -> int:
        """Ta bort rensade händelsers rader ur dagsloggen. Returnerar antal borttagna rader."""
        if self.base_dir is None or not event_ids:
            return 0
        wanted = set(event_ids)
        removed = 0
        self._shard_state.clear()
        for shard in sorted((self.base_dir / "shards").glob("*.jsonl")):
            lines = shard.read_text(encoding="utf-8").splitlines()
            kept = []
            for line in lines:
                try:
                    if json.loads(line).get("id") in wanted:
                        removed += 1
                        continue
                except ValueError:
                    pass
                kept.append(line)
            if len(kept) == len(lines):
                continue
            if kept:
                self._atomic_write(shard, "\n".join(kept) + "\n")
            else:
                shard.unlink()
        return removed

    def prune_shards(self, before_date: str) -> int:
        """Ta bort dagsloggens filer för datum före ``before_date`` (ÅÅÅÅ-MM-DD). Returnerar antal filer."""
        if self.base_dir is None:
            return 0
        removed = 0
        self._shard_state.clear()
        for shard in sorted((self.base_dir / "shards").glob("*.jsonl")):
            if shard.name[:10] < before_date:
                shard.unlink()
                removed += 1
        return removed

    def append_event_to_shard(self, event: RawContextEvent) -> Optional[Path]:
        if self.base_dir is None:
            return None
        shards_dir = self.base_dir / "shards"
        date_prefix = event.timestamp.strftime("%Y-%m-%d")

        line = json.dumps(
            {
                "id": event.event_id,
                "ts": event.timestamp.isoformat(),
                "src": event.source_type.value,
                "kind": event.kind.value,
                "app": event.app_name,
                "url": event.url,
                "ws": event.workspace,
                "txt": event.content[:280],
            },
            ensure_ascii=False,
        )
        line_tokens = estimate_tokens(line)

        state = self._shard_state.get(date_prefix)
        if state is None or not state[0].exists():
            existing = sorted(shards_dir.glob(f"{date_prefix}_shard_*.jsonl"), key=lambda p: (len(p.name), p.name))
            if existing:
                latest = existing[-1]
                state = (latest, estimate_tokens(latest.read_text(encoding="utf-8")), len(existing))
            else:
                state = (shards_dir / f"{date_prefix}_shard_001.jsonl", 0, 1)
        target, cur_tokens, index = state
        if cur_tokens and cur_tokens + line_tokens > self.max_shard_tokens:
            index += 1
            target, cur_tokens = shards_dir / f"{date_prefix}_shard_{index:03d}.jsonl", 0

        with target.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        self._shard_state[date_prefix] = (target, cur_tokens + line_tokens, index)
        return target

    def sync_present_context(self, episodes: Sequence[Episode], window_minutes: int) -> Optional[Path]:
        if self.base_dir is None:
            return None
        target = self.base_dir / "present_context.md"
        header = [
            f"# Presens-kontext (rullande fönster: senaste {window_minutes} min)",
            f"_Uppdaterad: {utc_now().isoformat()}_\n",
        ]
        body = [ep.compact_summary for ep in episodes] if episodes else ["_Ingen aktiv presens-episod ännu._"]
        self._atomic_write(target, "\n\n".join(header + body) + "\n")
        return target

    def sync_evergreen_kb(self, nodes: Sequence[KnowledgeNode]) -> Optional[Path]:
        if self.base_dir is None:
            return None
        target = self.base_dir / "evergreen_kb.md"
        lines = [
            "# Destillerad Kunskapsbas (Canonical & Evergreen)",
            f"_Uppdaterad: {utc_now().isoformat()}_\n",
        ]
        for n in nodes:
            lines.append(
                f"- **{n.title}** (`{n.node_type.value}`, {n.usefulness.tier.value.upper()} "
                f"{n.usefulness.composite_score:.2f}, status={n.verification_status.value}, "
                f"källor={','.join(n.sources_seen)})"
            )
            if n.facts:
                lines.append(f"  - Fakta: {' | '.join(n.facts[-3:])}")
            elif n.summary:
                lines.append(f"  - Sammanfattning: {n.summary}")
            if n.related_urls:
                lines.append(f"  - URL: {n.related_urls[0]}")
        self._atomic_write(target, "\n".join(lines) + "\n")
        return target
