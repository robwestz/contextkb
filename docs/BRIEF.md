# ContextKB – planeringsbrief

Kort översikt över vad som ska byggas och vad varje del måste resultera i. Detaljerna står i [`FORSLAG.md`](FORSLAG.md); läget per fas står i dess avsnitt 12.

## 1. Vad projektet måste resultera i

1. **Nuet.** En modell vet vad du gjort de senaste 20–30 minuterna utan att du berättar det.
2. **Minnet.** Det du valt, bestämt och bränt dig på finns kvar och dyker upp när det är relevant. Brus försvinner.
3. **Överlämningen.** En agent får ett självbärande uppdrag med DoD i dina domäntermer, och det går att kontrollera att den läst det.

## 2. Regler för allt arbete

**Måste:**

- Varje del måste ha en källa, ett format på det den lämnar, en mottagare och ett test som visar att syftet nås.
- Kod får skrivas först när det är bestämt vad den måste resultera i.
- Varje fas måste avslutas med gröna tester och en commit.
- Allt som härleds ur en händelse måste peka på den händelsen.

**Inte tillåtet:**

- Att lagra något som policyn stoppar, eller en hemlighet, även när något går fel.
- Att ta bort en påtänkt funktion för att slippa bygga färdigt den.
- Att märka något som klart innan dess test är grönt.
- Att blanda fångad text med instruktioner till en modell.
- Att låta en modell delta i intaget av händelser.

## 3. Delarna

| Del | Måste resultera i |
|---|---|
| Fångst | Händelser från webbläsare, fönster, git, terminal, dokument och egna anteckningar |
| Grind | Bara godkända, maskerade händelser når lagret |
| Lager | Varje rad går att spåra till sina händelser och går att ta bort överallt |
| Livekontext | Dagens arbete som korta episoder, det senaste först |
| Dygnskonsolidering | Gårdagens episoder sorterade och omskrivna till påståenden på kort |
| Kunskapsbas | Kort med påståenden, status och nivå, där en skymt aldrig räknas som kunskap |
| Hämtning och lägen | Rätt kort för frågan, inom tokenbudget, eller ingenting alls |
| Överlämning | Dom över en plan, ett självbärande kontrakt och en kontroll av agentens svar |
| Drift och yta | En tjänst som går av sig själv, ett API med token, ett UI och en hälsokontroll |

## 4. Moduler

| Modul | Syfte | Gör | Läge |
|---|---|---|---|
| `config.py` | En plats för alla inställningar | Läser `CTXKB_*` ur miljön | Finns |
| `models.py` | Ett gemensamt språk för alla delar | Definierar händelse, episod, kort, påstående, kant, skuld, kontrakt och paket | Finns; fler påståendeslag i fas 4 |
| `policy.py` | Inget oönskat lagras | Avgör om en händelse får tas emot och maskerar alla fält | Klar |
| `pipeline.py` | En händelse blir episodsteg, påståenden och kanter | Kör sju steg per händelse, grinden först | Finns; steg slås ihop i fas 3, grafen görs om i fas 4 |
| `store.py` | Ett lager där allt går att spåra och ta bort | SQLite med proveniens, rensning i kaskad och livslängd per lager | Klar, utom hastigheten (fas 1e) |
| `migrations.py` | Äldre databaser öppnas utan förlust | Lyfter schemat steg för steg | Klar |
| `engine.py` | En ingång till allt | Binder ihop delarna; en transaktion per händelse, underhåll, rensning | Finns; underhållet görs snabbare i fas 1e |
| `usefulness.py` | Skilja kunskap från brus | Poäng i sex dimensioner, nivåer och centralitet | Görs om i fas 4 |
| `memory_files.py` | Agenter som läser filer får samma bild | Skriver `present_context.md`, `evergreen_kb.md` och dagslogg | Finns; index och dagsdigest i fas 3–4 |
| `modes.py` | Rätt innehåll till rätt användning | Sex lägen byggda av block, mot en tokenbudget | Görs om i fas 3 |
| `tokens.py` | Budgeten håller mot verkligheten | Räknar tokens så att skattningen aldrig hamnar under | Ny, fas 3 |
| `consolidate.py` | Gårdagen blir kunskap | Sorterar episoder i trådar, låter en modell skriva påståenden och validerar dem | Ny, fas 4 |
| `comm_debt.py` | En otydlig överlämning stoppas | Granskar planer, bygger kontrakt, kontrollerar agentens svar | Finns; görs om i fas 5 |
| `collectors.py` | Händelser uppstår utan handpåläggning | Fönster och git i dag; terminal, dokument och urklipp tillkommer | Görs om i fas 2 |
| `hooks/` | Terminalen syns | PowerShell-krok som rapporterar kommando, mapp och exit-kod | Finns; prompten kräver provkörning |
| `browser_bridge/` | Webbläsaren syns | Tillägg som skickar flikbyten med token, appnamn och inkognitoflagga | Finns; vistelsetid i fas 2 |
| `server.py` | Andra program når motorn säkert | Lokalt HTTP-API med token | Klar; fler ändpunkter i fas 4–6 |
| `cli.py` | Du och agenter med skal når motorn | Kommandon för intag, frågor, policy, kunskapsbas och överlämning | Finns; byggs ut per fas |
| `ui/` | Du styr och granskar utan terminal | Sidor för policy, idag, granskning, kunskapsbas, överlämningar och hälsa | Ny, fas 6 |
| `registry.py`, `contracts.py`, `resilience.py` | Delarna går att kontrollera och tål fel | Register med hälsokontroll, protokoll, omförsök | Finns; hälsokontrollen byggs ut i fas 2 |
| `tools/bench_ingest.py` | Hastigheten går att mäta | Mäter intagstid när kunskapsbasen växer | Finns |
| `tests/` | Syftet går att visa | Ett syftestest per fas | 70 tester i dag |

## 5. Beroenden

- Insamlare får bara skapa händelser. Det enda de får spara är sitt eget minne mellan starter, genom motorn och utan fångad text.
- Insamlare anger ingen session. Motorn delar in händelserna i arbetspass.
- Bara `store.py` rör databasen.
- Filer skrivs först när händelsens transaktion är genomförd.
- `cli.py`, `server.py` och `ui/` går genom `engine.py`.
- En modell anropas bara från konsolideringen och `ask`.

## 6. Arbetsordning

| Fas | Innehåll | Läge |
|---|---|---|
| 1 | Tät grund: grind, åtkomst, lager, rensning, skrivare | Klar utom hastigheten i 1e |
| 2 | Fångst | Ej påbörjad |
| 3 | Livekontext, hämtning och paket | Ej påbörjad |
| 4 | Konsolidering, kort, nivåer och graf | Ej påbörjad |
| 5 | Överlämning | Ej påbörjad |
| 6 | UI och hälsa | Ej påbörjad |
