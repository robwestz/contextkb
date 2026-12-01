# -*- coding: utf-8 -*-
"""
Mäter intagstiden när kunskapsbasen växer (grinden för fas 1e i docs/FORSLAG.md).

    python tools/bench_ingest.py            # 10 000 händelser, ett nytt repokort per händelse
    python tools/bench_ingest.py 2000

Varje händelse bär ett nytt repo, en av fem arbetsytor och två av 47 taggar, så att både nya kort
och hårt belastade nav (projekt, begrepp) finns med. Utskriften är medianen per händelse i början
och vid jämna steg, samt tiden för ett underhåll i slutet. Väggklockan påverkas av vad datorn gör i
övrigt; processortiden (cpu) är måttet att jämföra mellan körningar.
"""

from __future__ import annotations

import statistics
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from context_kb import ContextEngine, ContextSourceType, EventKind, RawContextEvent  # noqa: E402
from context_kb.models import utc_now  # noqa: E402


def main(total: int) -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        engine = ContextEngine(db_path=str(Path(tmp) / "ctx.sqlite3"), memory_dir=str(Path(tmp) / "memory"))
        t0 = utc_now() - timedelta(days=3)
        times = []
        cpu = []
        checkpoints = sorted({100, total // 10, total // 2, total})
        for i in range(total):
            event = RawContextEvent(
                timestamp=t0 + timedelta(seconds=20 * i),
                session_id="bench",
                source_type=ContextSourceType.BROWSER,
                kind=EventKind.REPO_EXPLORE,
                app_name="chrome",
                url=f"https://github.com/org{i % 40}/repo{i}",
                workspace=f"w{i % 5}",
                tags=[f"t{i % 30}", f"u{i % 17}"],
                content=f"Tittar på repo {i}",
            )
            start, cpu_start = time.perf_counter(), time.process_time()
            result = engine.ingest_sync(event)
            times.append((time.perf_counter() - start) * 1000)
            cpu.append((time.process_time() - cpu_start) * 1000)
            assert result.accepted and not result.errors, result.errors
            if i + 1 in checkpoints:
                window = times[-100:]
                stats = engine.store.get_stats()
                print(
                    f"händelse {i + 1:>6}: median {statistics.median(window):6.1f} ms, "
                    f"cpu {statistics.mean(cpu[-100:]):6.1f} ms, högst {max(window):6.1f} ms | kort {stats['knowledge_nodes']}, "
                    f"kanter {stats['knowledge_edges']}, påståenden {stats['claims']}",
                    flush=True,
                )
        start, cpu_start = time.perf_counter(), time.process_time()
        engine.maintain(reference_time=t0 + timedelta(seconds=20 * total))
        print(f"underhåll: {time.perf_counter() - start:.1f} s, cpu {time.process_time() - cpu_start:.1f} s")
        engine.close()


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 10_000)
