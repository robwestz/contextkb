# ContextKB v1.0

En modulär, deterministisk lokal kontextdatabas, kunskapsbas och lägesmotor byggd för att:

1. Fånga din **stream of consciousness** (Windows aktivt fönster, Chrome/Canary-extension, Git-arbetsytor, CLI/HTTP-intag) bakom en strikt, UI-styrbar `CapturePolicy` (t.ex. blockera Chrome Canary Inkognito innan lagring).
2. Förädla rå aktivitet till en **växande kunskapsbas** (SQLite + WAL + FTS5 + kunskapsgraf + PageRank + rullande lokala minnesfiler) styrd av en explicit, förklaringsbar 6-dimensions **Användbarhetspoäng** (`EPHEMERAL -> ACTIVE -> CANONICAL -> EVERGREEN`).
3. Upptäcka och stänga **kommunikationsskuld** (10–15 %-lästäckningsregeln, dolda README-referenser och saknade utfalls-DoD) via en deterministisk revisor (`PASS / WARN / BLOCK`) och självbärande `HandoffContract`.
4. På sekunder montera förutsägbara, tokenbudgeterade **användningssätt (Modes)** via kod eller JSON.

Plan, måste-krav och byggläge står i [`docs/FORSLAG.md`](docs/FORSLAG.md).

## Snabbstart

```bash
# 1. Installera (kräver bara Python 3.10+ och pydantic>=2.0)
pip install -e .

# 2. Initiera lokal databas (~/.context_kb)
python -m context_kb init

# 3. Starta lokal bevakning + HTTP-brygga (127.0.0.1:8765) för Chrome-extensionen
python -m context_kb watch --git-root D:\repos --docs-root D:\repos

# 3a. Låt terminalen synas: lägg raden nedan i din PowerShell-profil ($PROFILE)
#     . "C:\sökväg\till\contextkb\hooks\contextkb.ps1"

# 3b. Ge tillägget åtkomst: skriv ut token och klistra in den i tilläggets inställningar.
#     Alla HTTP-anrop utom GET /health kräver 'Authorization: Bearer <token>'.
#     I Chrome Canary: sätt appnamnet till chrome_canary på samma sida.
python -m context_kb token

# 4. Ställ en snabbfråga mot presens-kontexten (redo att pipa in i Claude/Gemini CLI)
python -m context_kb ask "Vad kan univer användas till?" --mode present_quick_ask

# 4b. Anteckna ett beslut, en fallgrop eller ett mål (en agent anger --actor agent:<namn>)
python -m context_kb note decision "Vi använder SQLite som lager" --workspace context_studio

# 5. Granska en agentplan/README innan kodagenten får köra
python -m context_kb audit-handoff architecture_plan.md --workspace context_studio

# 6. Styr policy live (t.ex. slå på/av Chrome Canary Inkognito eller rensa retroaktivt)
python -m context_kb policy list
python -m context_kb policy toggle rule_chrome_canary_incognito --enable
python -m context_kb policy purge                      # allt som policyn nu blockerar, i alla lager
python -m context_kb policy purge --text "hemligt ord"  # allt som innehåller texten
python -m context_kb kb delete repo:owner/name         # ett kort med påståenden och kanter

# 7. Kör hela den automatiserade testsviten
python -m unittest discover -s tests -v
```

## Modulöversikt

- `context_kb/config.py` — Typad `CTXKB_*`-konfiguration + singleton.
- `context_kb/models.py` — Pydantic v2-datamodeller för alla flöden.
- `context_kb/contracts.py` — `@runtime_checkable` `Protocol`-kontrakt + `check_compliance()`.
- `context_kb/policy.py` — Deterministisk inkluderings-/exkluderingsmotor + sekretessmaskering.
- `context_kb/usefulness.py` — 6-dimensionell `UsefulnessScorer`, PageRank och `explain()`.
- `context_kb/memory_files.py` — Rullande `present_context.md`, `evergreen_kb.md` och tokenbegränsade JSONL-shards.
- `context_kb/store.py` — SQLite schema v2 (WAL + FTS5 + grafkanter + comm-debt + policy-state) där steg, påståenden och kanter pekar på sina källhändelser.
- `context_kb/migrations.py` — Schemamigreringar via `PRAGMA user_version` (v1 → v2 i en transaktion).
- `context_kb/comm_debt.py` — Systematisk revisor för 10–15 %-regeln, implicita antaganden och utfalls-DoD.
- `context_kb/pipeline.py` — 7-stegs pipeline där grinden (policy + maskering av alla fält) står först och avbryter vid fel.
- `context_kb/modes.py` — 4 komponerbara block + 6 standardlägen + deklarativ JSON-laddare.
- `context_kb/collectors.py` — Windows Win32 `ctypes`-fönsterföljare + Git-arbetsytabevakare.
- `context_kb/server.py` — Lokal HTTP JSON-server (`127.0.0.1:8765`) med token och ursprungskontroll, för Chrome-extension & framtida UI.
- `context_kb/cli.py` — Komplett CLI (`ctxkb` / `python -m context_kb`).
- `browser_bridge/` — Chrome/Chrome Canary MV3-extension med exakt `tab.incognito`-flagga och inställningssida för token, appnamn och profil.
