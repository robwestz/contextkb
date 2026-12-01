# ContextKB – sammanbyggt förslag

Utgår från commit `fc8ee70` på `main`. Arbetsgren: `bygg/v2`. Senast uppdaterad: 2026-11-29.

Dokumentet är både plan och lägesbild. En ny session börjar med avsnitt 1, 2 och 12.

## 1. Regeln

Fem krav gäller för allt som står här och för all kod som följer.

1. **Kedjekrav.** Varje del har källa, format på det den lämnar, mottagare och ett observerbart resultat.
2. **Strykförbud.** Påtänkt eller påbörjad funktion tas aldrig bort. Den byggs färdig.
3. **Syftestest.** Färdig betyder att syftet nås, visat med ett test i domäntermer.
4. **Leveransspärr.** Plan eller kod med öppna luckor levereras aldrig. Hinder redovisas som hinder.
5. **Metod.** Måste-krav först, sedan begränsningar, sedan uteslutning av alternativ som inte klarar dem.

## 2. Måste-krav och vad de utesluter

| # | Måste-krav | Utesluter | Följd i bygget |
|---|---|---|---|
| M1 | Inget som policyn stoppar och ingen hemlighet skrivs till disk, även vid fel | Pipeline som fortsätter efter fel; maskering per fält | Grinden körs först och avbryter vid minsta fel; alla fält maskeras |
| M2 | Det du tar bort försvinner överallt | Lagrad fritext utan källa; JSON-klumpar | Allt härlett är rader med källhändelser; filer och digest renderas ur rader |
| M3 | En skymt är ingen kunskap | Poäng med golv; kanter ur en enda uppräkning | Nivå kräver belägg över tid eller en handling |
| M4 | Paketet håller budget och innehåller det senaste | Skattning som underskattar; trimning från slutet | Räknare som överskattar; trimning från äldsta |
| M5 | Kunskapsinnehåll ska kunna läsas utan sin episod | Regelbaserad "destillering" | Förgyllning med modell i efterhand, med fast kortformat |
| M6 | Samma indata ger samma utdata där ingen modell deltar | Modell i intagsvägen | Modell bara i konsolidering och `ask`; dess utdata märks `claimed` eller `assumed` |
| M7 | BLOCK ska hindra | Dom som bara skrivs ut | Inget kontrakt utfärdas på BLOCK; skuld löses först vid PASS i grindkontrollen |
| M8 | Lokalt, en användare, Windows, inga nya körberoenden | SQLCipher, MCP-SDK, exakt tokenizer i drift | Token och loopback, NTFS-behörighet och BitLocker-kontroll, HTTP och CLI, överskattande räknare |
| M9 | Fångad text är data | Fångad text i samma struktur som direktiv | Inhägnad datasektion; kontraktet har egen mall |

## 3. Kedjan i korthet

```
Insamlare -> Grind -> Skrivare -> Nivå 0: händelser (14 dagar)
                                     |
                                     v
                           Nivå 1: livekontext (dagens episoder)
                                     |  nattligt, eller i kapp vid start
                                     v
                           Nivå 2: dygnskonsolidering (sortera, förgyll, validera)
                                     |
                                     v
                           Nivå 3: kunskapsbas (kort, påståenden, kanter, nivåer)
                                     |
          +--------------------------+---------------------------+
          v                          v                           v
   Lägen och paket (ask)     Överlämning (revisor,         Minnesfiler (presens,
          |                  kontrakt, grindkontroll)      evergreen, dagar, dagslogg)
          +---- Återkoppling: svar, röster, granskning, PASS/FAIL ----> Nivå 3
```

## 4. Kedjan del för del

Status: Finns, Byggs om eller Ny. Var delen byggs står i avsnitt 12.

### 4.1 Fångst

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Chrome-tillägg | Byggs om | Flikbyten i Chrome, Canary och Edge | `url_visit`, `search_query`, `repo_explore` med appnamn och profil från inställningssidan, exakt inkognitoflagga, vistelsetid | Grinden via HTTP med token | Med den globala inkognitoregeln av blockeras Canary-inkognito av sin egen regel |
| Fönsterinsamlare | Byggs om | Aktivt fönster och exe-sökväg | `app_switch`; tyst för webbläsare medan tillägget lever | Grinden | En arbetsdag ger ingen aktivitet i två episoder |
| Git-insamlare | Byggs om | Repomappar; minne i `collector_state` | `repo_clone` första gången, `code_context` per commit och branchbyte | Grinden | Fyra omstarter ändrar ingen poäng |
| Skalkrok (PowerShell) | Ny | Kommandorad, mapp och exit-kod efter varje kommando | `repo_clone` vid lyckad klon, `error_seen` vid felkod, `code_context` vid lyckad test- eller byggkörning. Övriga kommandon lagras aldrig; de räknas, och ett verktyg får ett kort efter fem användningar | Grinden via HTTP | `git clone git@…` och https-formen ger samma kort |
| Dokumentbevakare | Ny | Plan-, README- och promptfiler i valda mappar | `agent_handoff` med sökväg, radantal och hash | Grinden, sedan revisorn | Ny planfil har en dom inom en minut |
| Urklipp | Ny, källtypen finns | Text på högst 500 tecken; källan är av tills du slår på den | `note` med appen där texten kopierades | Grinden | Urklipp märkt av lösenordshanterare lagras aldrig |
| Anteckningar | Ny | `ctxkb note decision/pitfall/goal/note`, UI, agenter via CLI | `decision`, `error_seen`, `domain_goal`, `note` med aktör | Grinden | Agentens beslut lagras som `claimed`, ditt som `observed` |
| SIE-X-brygga | Finns | Händelsetext, om en extraktor är inkopplad | Begreppskandidater | Kort på nivån EPHEMERAL | Kandidat utan nytt belägg försvinner efter 30 dagar |

### 4.2 Grind, skrivare och lager

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Grind | Byggs om | Varje händelse | Maskerad, godkänd händelse eller avslag med regel-id | Skrivaren; avslagsräknare till Hälsa | Trasig regel ger avslag; kanarie i valfritt fält når aldrig disk |
| Skrivare | Ny | Händelser från HTTP, insamlare och CLI, en i taget: trådar väntar på motorns lås och andra processer på databasens skrivlås | En transaktion per händelse med ett delsteg per pipelinesteg; känt `event_id` ignoreras; filer skrivs efter commit; policyändringar från en annan process läses in före nästa händelse | Lagret | Avbruten process lämnar inga halva händelser |
| Lager v2 | Byggs om | Händelser, steg, påståenden, kanter | Varje härledd rad pekar på sina källhändelser | Rensning, status, hämtning | Se avsnitt 5 |
| Rensning | Byggs om | Ny regel, fritext eller borttaget kort | Kaskad genom alla lager, omskrivna filer, säker radering | Du, med förhandsvisning | Bytesökning på kanariesträng i databas och filer ger 0 träffar |
| Migreringar | Ny | Schemaversion i `user_version` | Stegvis uppgradering | Lagret | Dagens databas öppnas i v2 utan dataförlust |

### 4.3 Livekontext (nivå 1)

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Sessioner | Byggs om | Händelseström | Session per aktivitetspass, ny efter 30 min tystnad. Motorn sätter den; ett id den skapat (`ses_` + 12 hextecken) räknas aldrig som fångad text | Episoder; måttet "dagar sedd" | Insamlarnas fasta sessionsnamn påverkar ingen poäng |
| Episoder | Byggs om | Godkända händelser | Steg där upprepning slagits ihop ("växlar A och B, 14 gånger, 6 min") | Lägen, `present_context.md`, konsolidering | 40 fönsterbyten blir högst 5 steg |
| Dagslogg | Byggs om | Händelser | Shards på högst 4 000 tokens och `INDEX.md` med tid och episodtitel per fil | Agenter som läser filer; `ctxkb day` | Rätt fil hittas via index utan att fler öppnas |
| Episodsökning | Ny, indexet finns | `fts_episodes` | Episoder som matchar en fråga | `ctxkb recall`; läget `deep_research_synthesizer` | "Vad gjorde jag med univer?" ger rätt episod |

### 4.4 Dygnskonsolidering (nivå 2)

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Sortering | Ny | Gårdagens stängda episoder | Trådar per projekt och entitet; brus märks | Förgyllning; gallring | Omkörning av samma dag ger samma trådar |
| Förgyllning | Ny | En tråd och berörda kort, inhägnade som data | Påståenden i JSON med stegreferenser | Validering, sedan kort | Påstående utan giltig referens lagras aldrig |
| Dagsdigest | Ny | Dagens nya påståenden | `days/ÅÅÅÅ-MM-DD.md`, renderad ur rader | Du; granskning | Efter rensning saknas det rensade i digesten |
| Granskning | Ny | Digestens påståenden | Bekräfta, avvisa eller ersätt | Status på påståenden | Bekräftat påstående visas som `confirmed` i nästa paket |

### 4.5 Kunskapsbas (nivå 3)

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Kort och påståenden | Byggs om | Påståenden från händelser, förgyllning och granskning | Kort per typ med fasta fält (avsnitt 6) | Hämtning, `evergreen_kb.md` | Varje kort kan läsas utan sin episod |
| Nivåer och poäng | Byggs om | Belägg per kort | EPHEMERAL till EVERGREEN och en förklaring | Hämtning, gallring | Skymtat repo stannar EPHEMERAL; klon, fråga och återbesök ger CANONICAL |
| Graf | Byggs om | Kanter med källhändelser | Tre slag av kanter, alla med stöd i en händelse: samförekomst (`CO_OCCURRED_IN_EVENT`), handling mot projektet i samma händelse (`CLONED_INTO`, `DECIDED_IN`, `GOAL_OF`, `SEEN_IN`) och följd från föregående stegs främsta kort (`FOLLOWED_BY`). PageRank i underhållet | Poäng, grafblock | Ingen kant påstår något händelsen saknar stöd för. Reglerna vid intag är klara (fas 1e, `test_edges_only_say_what_the_event_shows`); hämtning över kanter med minst två källor kommer i fas 4 |
| Underhåll | Byggs om | Klocka i tjänsten; `ctxkb kb maintain` | Konsolidering, poäng, gallring, filsynk | Alla lager | Inget lager har rader äldre än sin gräns |

### 4.6 Hämtning och användning

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Hämtning | Byggs om | Fråga och nuets entiteter | Rangordnade kort på lägets lägsta nivå eller högre; ingen träff ger tom sektion | Lägen, kontrakt | Nonsensfråga ger noll kort |
| Paketmontering | Byggs om | Sektioner | Paket inom budget, nyast först, fångad text inhägnad | `ask`, HTTP, filer | Verkligt tokental håller budget i alla testpaket; senaste steget finns alltid med |
| `ask` | Byggs om | Paket | Svar från `llm_command`; fråga och svar blir händelser. `--print` ger bara paketet | Du; kortets öppna fråga | Samma fråga nästa dag visar gårdagens svar |
| Återkoppling | Byggs om | Röst på paket, granskning, grindresultat | Användning per kort | Poäng och nivåer | Kort som serveras utan att användas tappar rang |
| Minnesfiler | Byggs om | Episoder, kort, digest | `present_context.md`, `evergreen_kb.md`, `days/`, shards; atomärt skrivna | Agenter som läser filer | En läsare ser aldrig en halv fil |

### 4.7 Överlämning

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Revisor | Byggs om | Fil eller text | Dom och åtgärdslista; DoD kontrolleras på struktur | CLI, UI, presens, kontraktsbygget | Text med bara nyckelord får BLOCK |
| Kontrakt | Byggs om | DoD, kort, artefakten i numrerade avsnitt | Självbärande markdown med egen mall | Mottagande agent | Kontraktet kan följas utan någon annan fil |
| Grindkontroll | Ny | Agentens svar | PASS eller FAIL | Skulden; agentkortets uppmätta lästäckning | Påhittat citat ger FAIL |

### 4.8 Drift och yta

| Del | Status | Tar emot | Lämnar | Mottagare | Klart när |
|---|---|---|---|---|---|
| Tjänst | Byggs om | `ctxkb watch` | En process: insamlare, skrivare, klocka, HTTP | Allt | Inga skrivningar sker utanför skrivaren |
| Installation | Ny | `ctxkb install` | Autostart vid inloggning, token, skalkrok | Du | Efter omstart av datorn fångas händelser utan handpåläggning |
| HTTP-API | Byggs om | Anrop med token | Dagens ändpunkter samt granskning, grindkontroll och röst | Tillägg, UI, skript | Anrop utan token eller från webbsida avvisas |
| UI (`/ui`) | Ny, utlovat | API:t | Sidorna Policy, Idag, Granska, Kunskapsbas, Överlämningar, Hälsa | Du | Ny regel kan provköras mot de senaste 200 händelserna innan den sparas |
| Hälsa | Ny | Register och räknare | `ctxkb doctor`: insamlare, kö, senaste underhåll, avslag per regel, mappbehörighet, BitLocker | Du, UI | Död insamlare syns inom två minuter |
| CLI | Finns | Kommandon | Dagens 11 kommandon samt `install`, `doctor`, `note`, `review`, `gate`, `fb`, `recall`, `day`, `token` | Du, agenter med skal | Varje kommando har ett test |

## 5. Lagret (schema v2)

| Tabell | Innehåll | Ersätter | Raderas när |
|---|---|---|---|
| `events` | En rad per godkänd, maskerad händelse | – | Innehållet töms 14 dagar efter konsolidering. Fälten som regler matchar på ligger kvar så länge något pekar på händelsen |
| `episode_steps`, `step_events` | Steg i en episod och vilka händelser steget bygger på | `steps_json` | Steg utan kvarvarande händelser tas bort. Brusepisoder efter 14 dagar, övriga efter 90 |
| `knowledge_nodes` (kort) | Nyckel, typ, titel, nivå, poäng | – | När sista påståendet försvinner, eller EPHEMERAL utan nytt belägg i 30 dagar |
| `claims` | Ett påstående: kort, slag, text, status, giltighet. Även kortets adresser och taggar | `summary`, `facts_json`, `open_questions_json`, `related_urls_json`, `tags_json` | När sista källan försvinner eller du avvisar det |
| `claim_sources` | Påstående till händelse | – | Med händelsen |
| `knowledge_edges`, `edge_sources` | Relation mellan två kort och dess källhändelser | `evidence_json` | När sista källan försvinner |
| `packets`, `packet_cards` | Serverat paket och korten det innehöll | – | Efter 90 dagar |
| `contracts`, `gate_results` | Utfärdat kontrakt, dess källor, svar och utfall | – | Texten raderas om en källa rensas |
| `communication_debt` | Som i dag, samt vad som löste skulden | – | 90 dagar efter löst |
| `collector_state` | Insamlarnas minne mellan starter | Minne i processen | – |
| `ingest_rejects` | Antal avslag per regel och dag, utan innehåll | – | Efter 90 dagar |

Schemaversionen ligger i `PRAGMA user_version`. Databasen körs med `secure_delete` påslaget, även i FTS5, och WAL trunkeras efter rensning.

Fram till fas 4 räknas händelsernas 14 dagar från händelsens tidpunkt, och brus avgörs per episod: en episod utan entiteter är brus. Från fas 4 räknas dagarna från konsolideringen och brus avgörs per tråd. Kortens egen livslängd kommer med nivåerna i fas 4.

Rensning finns i tre former. `policy purge` tar bort allt som den aktiva policyn blockerar. `policy purge --text` tar bort allt som innehåller en text på minst tre tecken, även äldre material utan källa. `kb delete` tar bort ett kort med påståenden och kanter, medan händelser och episoder ligger kvar till sin gräns. Varje rensning sker i en transaktion och följs av omräknade poäng, omskrivna minnesfiler, städade FTS-index och trunkerad WAL.

Fritextrensningen söker i varje kolumn som kan bära fångad text. Kolumnerna står i `PURGE_TEXT_COLUMNS` i `store.py`, och ett test kräver att varje textkolumn i schemat antingen står där eller är uttryckligen undantagen. En ny tabell eller kolumn kan därför aldrig hamna utanför av misstag. Texten söks också så som den står inuti JSON-kolumner, och en träff i en episods härledda fält drar aldrig med sig resten av episoden. Policyn undantas, eftersom en regel som nämner texten ska stå kvar.

Flaggan `events.compacted` betyder att innehållet är tömt, och ingenting annat. Livslängden prövar händelsens faktiska innehåll, så en rad som v1 flaggade utan att tömma den töms ändå när gränsen passerats (schema v4).

Tak som håller raderna per kort och kant begränsade: ett påstående behåller sina 10 senaste källhändelser och en kant sina 50 senaste. En kants vikt är summan av de källor den behåller och har därmed ett tak. Slagen `seen`, `state` och `url` behåller högst 20 påståenden per kort, det första och de senaste.

Centraliteten (PageRank) räknas i underhållet. Intaget använder kortets senast kända värde, och ett nytt kort har 0 tills nästa underhåll. `ctxkb watch` kör underhållet vid start och därefter varje timme (`CTXKB_MAINTENANCE_INTERVAL_MINUTES`); utan tjänsten körs det med `ctxkb kb maintain`.

En tabell läggs till av migreringen i den fas där dess källa byggs. Version 3 (fas 1e) ger FTS-raderna ett radnummer härlett ur kortets eller episodens id. Version 2 (fas 1c) inför `episode_steps`, `step_events`, `claims`, `claim_sources` och `edge_sources`, låter steg bära sina entiteter och skulder peka på sin händelse. Övriga tabeller i listan kommer med sin fas.

Vid migreringen får ett påstående en händelse som källa bara om händelsen kan ha bidragit till just det kortet: rätt app, session, tidsintervall och entitet. Samma text i ett annat projekt räcker aldrig, och en tvetydig träff lämnas okänd hellre än gissad. Text i en v1-databas som inte går att spåra till en händelse behålls och får källan `legacy:<id>`. Sådana rader följer aldrig med när händelser rensas. De tas bort med fritextrensning eller när kortet tas bort.

## 6. Kunskapskortet

| Korttyp | Frågan kortet besvarar | Påståendeslag | Används i |
|---|---|---|---|
| Resurs (`repository`, `tool`, `url_resource`) | Vad är det och vad kom jag fram till? | `what`, `why`, `status`, `verdict`, `question`, `answer` | `present_quick_ask`, `deep_research_synthesizer` |
| Beslut | Vad gäller, varför, och vad valdes bort? | `decision`, `why`, `alternatives`, `scope` | `ide_meta_advisor`, `prompt_compiler`, kontrakt |
| Fallgrop | Hur känner jag igen felet och vad löser det? | `symptom`, `cause`, `fix`, `where` | `prompt_compiler`, kontrakt, vid ny `error_seen` |
| Domänmål | Vilket utfall ska synas och hur kontrolleras det? | `outcome`, `verify`, `scope` | `vibecoder_dod_architect`, kontraktets DoD |
| Projekt | Vad är syftet och läget? | `purpose`, `state` | Alla lägen, som nav för sina beslut, mål och fallgropar |
| Begrepp | Vad betyder det i mitt sammanhang? | `definition`, `used_in` | `deep_research_synthesizer` |
| Person eller agent | Vilken roll, och hur mycket läser den? | `role`, `read_coverage` | `comm_debt_auditor`, kontrakt |

Intaget skapar sju slag deterministiskt, ett per händelse och kort: `seen` (rå iakttagelse, alla korttyper), `question`, `status`, `decision`, `outcome`, `symptom` och `state`. Därtill bär kortet `url` och `tag` som påståenden med källa. Övriga slag i tabellen kommer från förgyllningen i fas 4. Påståendets status följer aktören: en agents händelse ger `claimed`, din ger `observed`.

Formuleringsregler för förgyllda påståenden, kontrollerade maskinellt före lagring:

1. Ett påstående per rad, högst 240 tecken.
2. Självbärande: inga hänvisningar utanför kortet. Revisorns lista över implicita fraser används som spärr.
3. Varje påstående har slag, status och minst en källhändelse.
4. Påståendet nämner kortets ämne vid namn.
5. Tid anges som datum.
6. Ett kort renderas på högst 180 tokens. Äldre påståenden av samma slag viker undan.

Exempel på renderat kort:

```
dream-num/univer · repository · CANONICAL
- what [claimed] Univer är ett ramverk för kalkylark och dokument i webbläsaren.
- why [observed] Univer utvärderas som inbäddad kalkylmotor i context_studio.
- status [observed] Univer klonades till context_studio 2026-11-29.
- question [observed] Vad kan univer användas till i mitt eget projekt?
```

## 7. Dygnskonsolideringen

Klockan i tjänsten kör konsolideringen första gången tjänsten är igång efter midnatt, och i kapp för missade dagar. Händelser töms aldrig före sin dags konsolidering.

1. **Stäng.** Episoder utan händelse på 180 sekunder stängs.
2. **Sortera, deterministiskt.** Episoder med samma projekt eller minst en gemensam entitet blir en tråd. En tråd utan entitet, handling och återbesök märks som brus.
3. **Observerade påståenden, deterministiskt.** Klon, commit, beslut, mål, fel och fråga från dig blir påståenden med status `observed`. Samma från en agent blir `claimed`.
4. **Förgyll, med modell.** Per tråd skickas stegen och berörda kort till `llm_command`, inhägnade som data. Svaret är JSON: kort, påståenden med slag, text, stegreferenser, `basis` (`stated` eller `inferred`) och eventuellt `supersedes`.
5. **Validera, deterministiskt.** Schema, formuleringsreglerna i avsnitt 6 och att varje referens finns i tråden. `stated` blir `claimed`, `inferred` blir `assumed`. Underkända påståenden räknas och kastas.
6. **Lagra.** Kort, påståenden, källor och kanter skrivs i en transaktion per tråd.
7. **Rendera dagsdigesten** ur dagens påståenden: trådar, beslut, fallgropar, öppna frågor och antaganden.
8. **Granska.** `ctxkb review` eller UI-sidan Granska. Bekräfta ger `confirmed`, avvisa raderar, ersätt märker det gamla `superseded`.
9. **Gallra.** Brustrådars episoder och händelser raderas vid 14 dagar. Övriga händelser töms enligt avsnitt 5.

Utan `llm_command` körs steg 1–3 och 6–9. Steg 4–5 köas, och Hälsa visar antalet väntande trådar.

## 8. Nivåer och poäng

Nivån kräver både grind och poängtröskel.

| Nivå | Grind | Tröskel | Följd |
|---|---|---|---|
| EPHEMERAL | Startläge | – | Serveras aldrig. Raderas efter 30 dagar utan nytt belägg |
| ACTIVE | Sedd två olika dagar, eller en handling, eller minst 3 min vistelsetid | 0,35 | Serveras i lägen knutna till nuet |
| CANONICAL | ACTIVE, minst en handling med status `observed` eller `confirmed`, samt projektkoppling eller använd i två paket | 0,55 | Serveras i alla lägen; skrivs till `evergreen_kb.md` |
| EVERGREEN | CANONICAL och ett `confirmed` påstående, eller använd under tre olika veckor | 0,72 | Gallras aldrig automatiskt |

En handling är en klon, ett beslut, ett mål, en löst fallgrop eller en besvarad fråga.

| Dimension | Vikt | Mäts på | 0 vid | 1 vid |
|---|---|---|---|---|
| Tvärkontext | 25 % | Dagar sedd, källtyper, centralitet över kanter med minst två källhändelser | 1 dag, 1 källtyp | 5 dagar, 3 källtyper |
| Beslutshävstång | 22 % | Antal handlingar med status `observed` eller `confirmed` | 0 | 3 |
| Hittbarhet | 15 % | Andel av de 20 senaste serveringarna där kortet användes | Aldrig använt | Alltid använt |
| Minneskurva | 15 % | 0,5^(dagar sedan senaste belägg / halveringstid); halveringstid 14 dagar × stabilitet | Långt bak | Belägg i dag |
| Tillförlitlighet | 13 % | Medel över påståendenas status: confirmed 1,0, observed 0,85, claimed 0,45, assumed 0,25, superseded 0,10 | – | – |
| Densitet | 10 % | Påståenden per 100 tokens renderat kort | 1 | 4 |

Mellan ändpunkterna är skalan linjär. Ett kort räknas som använt när dess namn förekommer i svaret, när paketet fick en plusröst, eller när kortet ingick i ett kontrakt som fick PASS.

Kalibrering sker i två steg. Fas 4 stängs mot ett syntetiskt facit i `tests/fixtures` (skymt, fråga, klon, återbesök). `ctxkb kb calibrate` kör sedan samma kontroll mot kort du märkt på sidan Granska och föreslår justerade trösklar.

## 9. Hämtning och lägen

Ett recept gäller för alla lägen.

1. **Ankare:** entiteter i den aktiva episoden samt frågans ord.
2. **Kandidater:** FTS-träffar i kortens titel och påståenden, samt grannar ett hopp från ankarkorten över kanter med minst två källhändelser.
3. **Filter:** lägets korttyper och lägsta nivå. `superseded` visas bara i historikläge.
4. **Rang:** relevans × (0,5 + 0,5 × poäng). Ankarkort går först. Ingen träff ger tom sektion med texten "inga träffar".
5. **Rendering:** fast mall per korttyp, varje påstående med status, högst 180 tokens per kort.
6. **Budget:** andel per sektion enligt läget. Presens trimmas från äldsta steget, kort från lägsta rang.
7. **Logg:** paket-id och serverade kort sparas för återkoppling.

| Läge | Korttyper | Lägsta nivå | Budget: presens / kort / övrigt | Levererar |
|---|---|---|---|---|
| `present_quick_ask` | Alla | ACTIVE | 60 / 40 / 0 | Svar på en fråga om det du gör nu |
| `ide_meta_advisor` | Projekt, resurs, beslut, fallgrop | ACTIVE | 35 / 45 / 20 graf | Råd inför ett arkitektur- eller verktygsval |
| `vibecoder_dod_architect` | Domänmål, beslut, projekt, resurs | ACTIVE | 30 / 45 / 25 skuld | DoD i domäntermer och 2–4 frågor om luckor |
| `comm_debt_auditor` | Beslut, fallgrop, projekt, domänmål, agent | ACTIVE | 25 / 30 / 45 skuld | Lista över implicita referenser och krav på kontraktet |
| `prompt_compiler` | Domänmål, beslut, resurs, fallgrop | CANONICAL | 30 / 50 / 20 skuld | Självbärande prompt för en kodagent |
| `deep_research_synthesizer` | Alla | CANONICAL | 15 / 45 / 40 graf och episodsökning | Samband mellan tidigare utforskat och nuvarande fråga |

Lägen i JSON följer samma recept. Alla lägen nås via `ctxkb ask`, `POST /assemble` och UI-sidan Idag.

Tokenräknaren är en skattning som ska överskatta. Ett test jämför mot en riktig räknare, som bara är testberoende, och divisorn sänks tills skattningen är minst lika hög som facit i alla testpaket.

## 10. Överlämning

1. **Källa:** dokumentbevakaren, `ctxkb audit-handoff <fil>` eller `ctxkb handoff`.
2. **Revision:** tre axlar som i dag. DoD-axeln kräver en sektion med rubriken DoD där varje punkt har ett mätetal, ett kommando eller en exit-kod, samt en rad som börjar med "Verifiering:". Filreferenser ska finnas på disk och vara inbäddade.
3. **Dom:** PASS, WARN eller BLOCK med åtgärdslista. Visas i CLI med exit-kod 0, 1 eller 3, i presens-kontexten och på UI-sidan Överlämningar.
4. **Kontrakt:** byggs bara på PASS eller WARN. Innehåll: DoD med id per punkt, beslut och fallgropar som krav, artefakten uppdelad i numrerade avsnitt om högst 60 rader, och grindens uppgifter. Kontraktets egen text får PASS i revisionen.
5. **Grindens uppgifter:** återge varje DoD-punkt med id, lista filer som ändras, och citera ordagrant ur avsnitt som ContextKB pekar ut. Avsnitten väljs deterministiskt ur dokumentets andra halva.
6. **Grindkontroll:** `ctxkb gate verify <kontrakt-id> <svarsfil>` ger PASS eller FAIL. Citaten ska finnas ordagrant i utpekat avsnitt.
7. **Följder:** skulden löses vid PASS. Andelen godkända citat blir agentens uppmätta lästäckning på agentkortet och ersätter 15 % när minst fem mätningar finns. Fram till dess står "antagande: 15 %, ej uppmätt".

## 11. Inga lösa ändar

| Händelsetyp | Källa | Mottagare |
|---|---|---|
| `app_switch` | Fönsterinsamlare | Episoder |
| `url_visit`, `search_query`, `repo_explore` | Chrome-tillägg | Episoder; resurskort |
| `repo_clone` | Skalkrok, git-insamlare | Resurskort som handling; projektkort |
| `code_context` | Git-insamlare, skalkrok | Projektkort |
| `agent_ask` | `ask`, UI | Fråga och svar på berört kort |
| `agent_handoff` | Dokumentbevakare, `handoff`, agenter via CLI | Revisorn |
| `decision` | `note`, granskning | Beslutskort |
| `error_seen` | Skalkrok, `note` | Fallgropskort |
| `domain_goal` | `note`, DoD-punkter i kontrakt | Domänmålskort |
| `note` | `note`, urklipp | Episoder; förgyllning |

| Källtyp | Insamlare |
|---|---|
| `browser` | Chrome-tillägg |
| `ide` | Git-insamlare, fönsterinsamlare |
| `terminal` | Skalkrok, fönsterinsamlare |
| `chat_agent` | `ask`, agenter via CLI |
| `clipboard` | Urklipp |
| `document` | Dokumentbevakare |
| `system` | Fönsterinsamlare |

| Korttyp | Skapas av |
|---|---|
| `repository` | URL eller klon på valfri git-värd, normaliserad |
| `tool` | Binärnamn i skalkroken efter fem användningar; förgyllning |
| `concept` | Taggar, SIE-X, förgyllning |
| `project` | Arbetsyta |
| `decision`, `pitfall`, `domain_goal` | Händelser av respektive slag; kandidater från förgyllning |
| `url_resource` | Annan URL med minst 3 min vistelsetid eller återbesök en annan dag |
| `person_or_agent` | Aktörer och kontraktsmottagare |

| Status | Sätts när |
|---|---|
| `observed` | Påstående ur din egen händelse |
| `claimed` | Påstående ur en agents händelse, eller förgyllning med `stated` |
| `assumed` | Förgyllning med `inferred`; implicita antaganden som revisorn hittar i en handoff |
| `confirmed` | Du bekräftar i granskning eller med `kb feedback --confirm` |
| `superseded` | Ett nytt bekräftat eller observerat påstående av samma slag ersätter det gamla |

| Finns i dag utan mottagare | Mottagare |
|---|---|
| `fts_episodes` | Episodsökning |
| Shards | Dagslogg med index |
| `language` | Sätts i grinden; styr språk i förgyllning och rendering |
| `environment` | `production` kräver godkänd Hälsa vid start |
| `REDACT_ONLY` | Tvingar maskering även när den globala är av |

## 12. Byggordning och läge

Varje rad avslutas med gröna tester och en commit. Siffror märkta "förslag" är dina att ändra.

| Fas | Innehåll | Grind | Läge |
|---|---|---|---|
| 1a | Grind: avbryter vid fel, maskerar alla fält, validerar regler, UTC | Kanarie i valfritt fält når aldrig disk; trasig regel ger avslag | Klar. `tests/test_gate.py`, 15 tester |
| 1b | HTTP: token, ursprungskontroll, delat lås; tillägget skickar token och appnamn | Anrop utan token eller från webbsida avvisas | Klar. `tests/test_http_access.py`, 12 tester. Tilläggets inställningssida kräver provkörning i Chrome och Canary |
| 1c | Lager v2 och migrering från v1 | v1-databas öppnas utan förlust | Klar. `tests/test_store_v2.py`, 10 tester. En databas skapad med v1-koden gav samma kort, antal och kantvikter efter öppning |
| 1d | Rensning i kaskad, säker radering, livslängd per lager | Bytesökning på kanariesträng ger 0 träffar | Klar. `tests/test_purge.py`, 10 tester. Kortens livslängd (EPHEMERAL, 30 dagar) kommer med nivåerna i fas 4 |
| 1e | Skrivare, en transaktion per händelse, idempotens; PageRank ut ur intaget | Avbrott lämnar inga halva händelser; intag under 20 ms vid 10 000 kort (förslag) | Pågår. Avbrottsgrinden är passerad (`tests/test_writer.py`, 7 tester): transaktion per händelse, delsteg per pipelinesteg, idempotens, policy mellan processer, PageRank ur intaget. Gjort för tidsmålet: kanter skapas bara för det händelsen visar (ca 5 per händelse i mätverktyget mot tidigare 17), kort läses utan källrader vid intag, sökindexet skrivs bara om när indexerad text ändrats, underhållet skriver bara ändrade poäng. Tidsmålet är inte bekräftat: senaste mätningen på en obelastad dator (före dessa ändringar) gav 22 ms vid 100 kort och 58 ms vid 5 000, och mätningarna efteråt gjordes medan datorn var hårt belastad av annat. Sida vid sida under samma belastning, vid 500 kort: 61 ms processortid per händelse mot 77 ms före ändringarna. Kvar: kör `python tools/bench_ingest.py` på en obelastad dator och jämför mot målet |
| 2a | Sessioner per arbetspass, egna anteckningar (`note`), git-insamlare med minne mellan starter, GitHub-adresser i alla former | Insamlarnas fasta sessionsnamn påverkar ingenting; omstart ändrar ingen poäng | Klar. `tests/test_capture.py`, 15 tester |
| 2b | Fönsterinsamlare (Canary på programmets sökväg, tyst om webbläsaren när tillägget just rapporterat), vistelsetid och lästa sidor, skalkrok för PowerShell, dokumentbevakare | Samma aktivitet rapporteras en gång; klon, fel och testkörning i terminalen blir händelser; en ny planfil får en dom | Klar på tjänstens sida: `tests/test_capture_sources.py`, 13 tester, varav ett kör kroken från en riktig PowerShell. Kräver provkörning: tilläggets vistelsetid i Chrome och Canary, och krokens prompt i en interaktiv terminal |
| 2c | Urklipp (av tills du slår på det), `install`, `doctor` | Fångsten går igång efter omstart; en stoppad insamlare syns inom två minuter | Ej påbörjad |
| 3 | Livekontext: sammanslagna steg, hämtning, paket, räknare, inhägnad, `ask` med svar, dagslogg, episodsökning | Budget hålls mot riktig räknare; senaste steget alltid med; nonsensfråga ger noll kort | Ej påbörjad |
| 4 | Konsolidering, kort, nivåer, poäng, graf, underhåll, digest, granskning | Skymt stannar EPHEMERAL; inget påstående utan källa | Ej påbörjad |
| 5 | Överlämning: revisor, kontrakt, grindkontroll, uppmätt lästäckning | Nyckelordstext får BLOCK; påhittat citat ger FAIL | Ej påbörjad |
| 6 | UI och Hälsa i UI | Varje sida gör det tabellen i 4.8 säger | Ej påbörjad |

## 13. Gränser

- ContextKB kan aldrig hindra en extern agent från att koda. Det som utlovas är att inget kontrakt utfärdas på BLOCK och att agentens svar får ett kontrollerbart PASS eller FAIL.
- Allt som fångas kan hamna i en prompt till den modell du konfigurerar. Det som aldrig får nå en modell ska stoppas i policyn.
- Skyddet gäller andra användare och förlorad disk. Program som körs som du kan läsa databasen.
- Modellens påståenden förblir `claimed` eller `assumed` tills du eller en observation bekräftar dem.
- Tillägget, fönstertitlar och UI kan bara verifieras fullt ut i riktig miljö. Sådana punkter märks "kräver provkörning" i avsnitt 12.

## 14. Val som är dina

- `llm_command`: kommandot som tar en prompt på stdin och skriver svaret på stdout. Behövs från fas 3.
- Bevakade mappar för git och dokument.
- Siffrorna märkta "förslag".
