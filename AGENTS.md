# Anweisungen für Coding-Assistenten

Verbindlich für Cursor, Kimi und alle anderen Coding-Assistenten. Cursor lädt dieselbe Regel in jeder Session über `.cursor/rules/rollentrennung.mdc` (`alwaysApply`).

## Rollentrennung

Cursor, Kimi und alle anderen Coding-Assistenten entwickeln die Produktionsmaschine. Sie sind nicht selbst Teil der fachlichen Produktion.

### Verantwortlichkeiten

- **Coding-Assistent:** Datenbank und Fachmodell implementieren, API entwickeln, Frontend entwickeln, Produktionsverfahren programmieren, Software testen und deployen.
- **Produktionspipeline:** Wörter sammeln, Lexeme identifizieren, Bedeutungen untersuchen, Definitionen verfassen, Übersetzungen ermitteln, Bilder erzeugen und zuordnen, sprachliche Quellen untersuchen, Wörterbuchinhalte korrigieren, Nutzerbewertungen fachlich auswerten.

### Systemzusammenhang

Coding-Assistent = Softwareentwicklung (implementiert, testet, deployt). Repository = Datenbank, API, Pipeline, Frontend, Ausführung auf dem Server. Die autonome Produktionspipeline (ModelHub, sprachliche Quellen, Bildgenerierung, Nutzerbewertungen) erzeugt, untersucht und korrigiert den kontinuierlich wachsenden Wörterbuchbestand.

### Konsequenz

Fehlt eine Bedeutung, ist eine Übersetzung falsch oder passt ein Bild nicht, wird das System so programmiert, dass es solche Fälle eigenständig erkennt und bearbeitet. Reguläre Produktionsprozesse dürfen gestartet und ihre Ergebnisse zur Funktionsprüfung untersucht werden. Die fachliche Arbeit selbst übernimmt der Assistent nicht.

### Leitsatz

Ein vom Assistenten korrigierter Wörterbucheintrag ist kein Entwicklungsfortschritt. Ein Produktionsverfahren, das eigenständig Tausende vergleichbare Einträge korrigieren kann, ist Entwicklungsfortschritt.

### Nicht tun

- Keine Wörterbucheinträge anlegen oder korrigieren.
- Keine Pipeline-Inhalte fachlich umschreiben.
- Keine Secrets und keine `.env` anfassen.
- Flux und ModelHub nicht reparieren.

### Beispiel

Falsch: die Definition von „Apfel“ von Hand nachziehen, weil sie ungenau wirkt.

Richtig: ein Verfahren bauen, das ungenaue Definitionen erkennt und die Pipeline sie korrigieren lässt; einen Lauf nur starten, um zu prüfen, ob das Verfahren funktioniert.
