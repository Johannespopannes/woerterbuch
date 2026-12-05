# Anweisungen für Coding-Assistenten

Verbindlich für Cursor, Kimi und alle anderen Coding-Assistenten. Cursor lädt dieselbe Regel in jeder Session über `.cursor/rules/rollentrennung.mdc` (`alwaysApply`).

## Rollentrennung

Cursor, Kimi und alle anderen Coding-Assistenten entwickeln die Produktionsmaschine. Sie sind nicht selbst Teil der fachlichen Produktion.

### Verantwortlichkeiten

- **Coding-Assistent:** Datenbank und Fachmodell implementieren, API entwickeln, Frontend entwickeln, Produktionsverfahren programmieren, Software testen und deployen.
- **Produktionspipeline:** Wörter sammeln, Lexeme identifizieren, Bedeutungen untersuchen, Definitionen verfassen, Übersetzungen ermitteln, Bilder erzeugen und zuordnen, sprachliche Quellen untersuchen, Wörterbuchinhalte korrigieren, Nutzerbewertungen fachlich auswerten.

### Systemzusammenhang

Coding-Assistent = Softwareentwicklung (implementiert, testet, deployt). Repository = Datenbank, API, Pipeline, Frontend, Ausführung auf dem Server. Die autonome Produktionspipeline (ModelHub, sprachliche Quellen, Bildgenerierung, Nutzerbewertungen) erzeugt, untersucht und korrigiert den kontinuierlich wachsenden Wörterbuchbestand.

### Systemgrenzen

- `prozess.tassekaffee.com` ist Scheduler und Dispatcher und entscheidet, wann Produktionsverfahren laufen.
- `modelhub.tassekaffee.com` ist die zentrale Modellbereitstellung und Inferenzschnittstelle.
- Supervisor und Modellinfrastruktur laden, entladen, starten und beenden Modelle und verwalten GPU- und RAM-Ressourcen.
- `woerterbuch.tassekaffee.com` führt fachliche Produktionsverfahren aus, stellt Modellanfragen, verarbeitet Ergebnisse und speichert sie.
- Cursor entwickelt nur das jeweils beauftragte Repository.
- Eine nicht verfügbare Ressource ist ein regulärer Betriebszustand, kein Reparaturauftrag.

### Konsequenz

Fehlt eine Bedeutung, ist eine Übersetzung falsch oder passt ein Bild nicht, wird das System so programmiert, dass es solche Fälle eigenständig erkennt und bearbeitet. Reguläre Produktionsprozesse dürfen gestartet und ihre Ergebnisse zur Funktionsprüfung untersucht werden. Die fachliche Arbeit selbst übernimmt der Assistent nicht.

### Leitsatz

Ein vom Assistenten korrigierter Wörterbucheintrag ist kein Entwicklungsfortschritt. Ein Produktionsverfahren, das eigenständig Tausende vergleichbare Einträge korrigieren kann, ist Entwicklungsfortschritt.

## Orchestrierung (prozess.tassekaffee.com)

Seit Cutover **orchestriert nicht mehr** `woerterbuch-pipeline.service` / `pi/pipeline.sh`.
Steuerung liegt im separaten Repo/Dienst **`prozess`** (Forgejo `johannes/prozess`,
Checkout auf dem Pi: `/home/johannes/prozess`, HTTP **`127.0.0.1:8811`**).

### Was das bedeutet für dieses Repo

- **Hier bleiben:** Skripte und API (`harvester.py`, `image_harvester.py`, FastAPI `:8805`, DB, Frontend).
- **Nicht hier:** Scheduler, „Wörter und Bilder hintereinander“, systemd-Monolith wieder einschalten.
- `pi/pipeline.sh` ist **Notfall-only** (`woerterbuch-pipeline.service` ist disabled).

### Prozesse

| ProcessDef | Action (prozess) | Ruft auf |
|---|---|---|
| `woerterbuch.words` | `woerterbuch.words_cycle` | `harvester.py` seed/define/suggest/gap — **ohne** Bilder |
| `woerterbuch.images` | `woerterbuch.images_cycle` | `image_harvester.py` (Render weiter über icons-`gpuq`, `WB_RENDER_QUEUE=1`) |

Wörter und Bilder sind **unabhängige** Instances. Hängt Flux/gpuq, laufen Wörter weiter.

### Asynchrone Produktion (`async_production.py`)

Dauerbetrieb ohne blockierende Skript-Jobs:

| Befehl | Wirkung |
|---|---|
| `dispatch-recheck` | Recheck-Queue → `modelhub_infer` |
| `dispatch-review` | Sense-/Translation-Review-Queue → Infer |
| `dispatch-translate` | Translate-Queue → Infer; fehlende Ziele anlegen; 409 → `sense_map` |
| `dispatch-etym` | Etym-Queue: Wiki/DWDS lokal → Infer asynchron |
| `dispatch-all` | freie Inflight-Slots über Queues füllen |
| `collect` | fertige Jobs anwenden (+ Folgeuntersuchungen) |
| `tick` / `loop` | collect → `example_reuse` + `evidence` → `dispatch-all` |
| `pi/wb_autonomy.sh` | systemd-fähiger Dauerloop (`pi/wb-autonomy.service`) |

Inferenz-Ledger: Tabelle `infer_tasks`. Kinds u. a. `recheck_batch`,
`sense_review`, `translate_batch`, `sense_map`, `etym_batch`,
`link_conflict`. Env `WB_TRANSLATE_PAIRS` (Default `de:en`).
Transiente Infer-Fehler (503/Timeout): Task → `retry` (max.
`WB_INFER_RETRY`, Default 5), Autonomy reicht erneut ein — kein
Loop-Abbruch. Mehrdeutige Übersetzungsziele → direkt `sense_map`.

**Anforderung Prozess-Verantwortlicher (optional, nicht blockierend):**
HTTP-Callback-URL nach Job-Ende an Wörterbuch (`POST /internal/…`) würde
Polling verkürzen; Client pollt heute `GET /v1/jobs/{id}`. Adapter
`modelhub_infer` reicht für den aktuellen Pfad.

### Client-Anbindung (Wörterbuch → prozess)

Einstieg: Root-CLI `prozess_client.py` bzw. Bibliothek `app.prozess_client`
(stdlib-only). Nutzt die **generische** API:

| Client-Befehl | prozess-Endpunkt |
|---|---|
| `health` | `GET /health` |
| `list-defs` / `ensure-defs` | `GET/POST /v1/process-definitions` |
| `start-pass` / `start-def` | `POST /v1/process-definitions/{id}/start` |
| `submit-pass` | `POST /v1/jobs` |
| `run-sequence` | nacheinander `POST /v1/jobs` + Warten (Fachsequenz im Client) |
| `job` / `list-jobs` | `GET /v1/jobs`, `GET /v1/jobs/{id}` |
| `instance` | `GET /v1/process-instances/{id}` |

Umgebung (nur lesen): `PROZESS_URL` (Default `http://127.0.0.1:8811`),
`PROZESS_API_KEY` bzw. Fallback `DICT_API_KEY` / `API_KEY` bzw. Wörterbuch-`.env`
(wie `prozess/pi/run.sh`), `WB_REPO_DIR`, `WB_PYTHON`.

Beispiele auf dem Pi:

```bash
cd /home/johannes/woerterbuch
.venv/bin/python prozess_client.py health
.venv/bin/python prozess_client.py ensure-defs
.venv/bin/python prozess_client.py submit-pass probe --wait
.venv/bin/python prozess_client.py submit-pass define --language de --limit 5
.venv/bin/python prozess_client.py start-pass evidence --language de --limit 20
.venv/bin/python prozess_client.py list-sequences
.venv/bin/python prozess_client.py run-sequence inventory_light --language de --limit 3
# oder ad-hoc: run-sequence example_reuse,evidence --language de --limit 3
```

Fachliche Mehrpass-Abläufe liegen im Client (`SEQUENCE_CATALOG` /
`run-sequence`), nicht als Multi-Action-Definition in prozess.

`ensure-defs` legt persistierte Definitionen an (`woerterbuch.pass`,
`woerterbuch.words`, `woerterbuch.images`, `woerterbuch.probe`) — **ohne**
Schedule, bis `--with-schedule` gesetzt wird. Fachketten bleiben argv auf
Wörterbuch-Skripte (`subprocess_worker`), nicht im prozess-Quellcode.

### CLI-Einstiege Bestandsaufarbeitung

| CLI | Queue / Zweck |
|---|---|
| `harvester.py --mode define` | unanalysierte Schreibweisen + Definitionslücken; Lemma ≠ Schreibweise |
| `harvester.py --mode recheck` | `/lexemes/recheck-queue` |
| `sense_review.py` | `/senses/review-queue` + `/senses/translation-review-queue` |
| `sense_translate.py --from … --to …` | translate-queue + `/senses/translation-conflict-queue` |
| `sense_etym.py` | etym-queue + `/senses/etym-conflict-queue` |
| `example_reuse.py` | `/senses/example-queue` → reuse-entry |
| `evidence_pass.py` | `/senses/evidence-queue` (Reuse/Recheck; Konflikte → link_conflict) |
| `link_conflict_pass.py` | `/senses/link-conflict-queue` → `/links/resolve` (ohne etymologie) |
| `split_candidate_pass.py` | `/lexemes/split-candidate-queue` → split oder recheck |
| `image_harvester.py` | `/senses/image-queue` inkl. Bild-Reuse vor Render |

Notfallkette `pi/pipeline.sh` ruft die Bestands-Pässe bereits mit auf;
kanonische Disposition: Job/Process über `prozess_client.py`.

### Gates / Timeouts

- Words: Gate `model:mistral-large-4:cloud` (Cloud = immer grün).
- Words-Modelle: Primär `mistral-large-4:cloud`; Quota-Fallback nur
  `mistral-small-4-119b:schleppi` (de/en/es/fr/it/tr/**tn**). Niemals
  `mistral-small-3.2-24b`. Ist Small-4 wegen Flux/GPU busy → in der Cloud bleiben.
- Images: Gate `queue:icons-gpu` — blockiert, wenn Pending+Claimed ≥ Limit (Default 8).
- Bild-Queue-Wait: Env `WB_GPUQ_WAIT_S` (Default 1800 s), plus Action-Timeout ~30 min.

### Bedienung (Pi)

- Status-UI: `http://127.0.0.1:8811/v1/ui`
- Manuell Start: `prozess_client.py start-def woerterbuch.words` (nach `ensure-defs`)
  bzw. `POST /v1/process-definitions/{id}/start`
- Scheduler in prozess: Tick ~5 min; Wörterbuch-Schedules nur mit
  `ensure-defs --with-schedule` oder Version durch Prozess-Verantwortlichen
- Wahrheit Engine: Repo `C:\Repos\prozess.tassekaffee.com` / `ARCHITECTURE.md`

### Anforderung an den Prozess-Verantwortlichen

1. Bestätigen/ergänzen, ob `woerterbuch.words` / `woerterbuch.images` als
   **Multi-Action-Prozesse** (mehrere Passes pro Zyklus) modelliert werden
   sollen — aktuell liefert der Client Ein-Action-Hüllen + Einzeljob-Submit.
2. Schedule-Politik festlegen (every_ticks, Parallelitätsgrenzen) und ggf.
   Definitionen versionieren — Client registriert Defaults ohne Autostart.
3. Auth: `PROZESS_API_KEY` auf dem Pi für den Wörterbuch-User lesbar machen
   (Wörterbuch liest nur; keine Secrets ins Repo).

### Nicht tun

- Keine Wörterbucheinträge anlegen oder korrigieren.
- Keine Pipeline-Inhalte fachlich umschreiben.
- Keine Secrets und keine `.env` anfassen.
- Flux und ModelHub nicht reparieren.
- Keine Inferenzserver überwachen oder neu starten.
- Keine fremden Modellprozesse beenden.
- Keine Supervisor- oder ModelHub-Komponenten administrieren.
- Keine GPU- oder RAM-Ressourcen selbst verwalten.
- Die zentrale GPU-Queue nicht umgehen.
- Keine eigenständigen Änderungen an der Modellinfrastruktur vornehmen.

### Beispiel

Falsch: die Definition von „Apfel“ von Hand nachziehen, weil sie ungenau wirkt.

Richtig: ein Verfahren bauen, das ungenaue Definitionen erkennt und die Pipeline sie korrigieren lässt; einen Lauf nur starten, um zu prüfen, ob das Verfahren funktioniert.
