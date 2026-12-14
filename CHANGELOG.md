# Versionsverlauf

Dieses Dokument hält nutzerrelevante Änderungen fest. Versionen folgen dem
Schema `MAJOR.MINOR.PATCH`.

## Werkstatt

- Serienanalyse, Vorschläge und Trainingsvorbereitung lassen sich über die
  Werkstatt starten. Aufträge erscheinen in der globalen Jobliste.
- Bilddatensätze verwenden pro Aufbau einen eigenen Ordner, damit frühere
  Bilder nicht versehentlich erneut ins Training gelangen.

## Gesichtserkennung — 2026-12-14

- Neu: `cluster-faces` berechnet die Gesichts-Merkmale aller offenen Gesichter
  einmalig (gespeichert, fortsetzbar), gruppiert sie nach Person und schreibt
  die Prüfseite `Series/face_review/index.html`. Im Werkstatt-Bereich
  „Gesichter und Stimmen“ gibt es dafür den Knopf „Gesichter gruppieren“.
- Neu: `assign-face-cluster` ordnet eine ganze Gruppe einer Figur zu und gleicht
  danach den Rest der Serie automatisch ab; `reject-face-cluster` sortiert
  Statisten, Mischgruppen oder gezeichnete Gesichter aus. Ohne geprüfte Gruppe
  wird nie automatisch zugeordnet.
- Neu: `link-faces-online` benennt Gesichtsgruppen anhand öffentlicher
  Besetzungsfotos (TMDB mit Schlüssel in `config.yaml`, Jikan für Anime). Nur
  eindeutige Treffer (Gesicht und Figurenname) werden zugeordnet, der Rest
  erscheint als Vorschlag. Läuft am Ende von `analyze-series` automatisch.
- Neu: „Zuordnung zurücknehmen“ (`unassign-face-cluster`) öffnet die Gesichter
  einer Gruppe wieder und verhindert die erneute automatische Online-Zuordnung.
- Neu: `show-scene-cast` zeigt pro Szenenbild, welche Figuren erkannt wurden.
- Korrektur: Das lokale LLM meldet beim (Neu-)Start 503 „Loading model“. Die
  Analyse wartet jetzt auf `/health` und wiederholt die Anfrage, statt die
  Folge als fehlgeschlagen zu markieren (zuvor 8 Violet-Evergarden-Folgen).
- Korrektur: Ein nicht startbares ComfyUI (z. B. Windows-Installation auf dem
  Linux-NAS) wird als klare Meldung gemeldet statt als Netzwerkausfall im
  Fünf-Sekunden-Takt.

## Korrekturen — 2026-12-06

- Szenenbilder werden auf tatsächlichen Videoframes abgetastet. Eine einzelne
  Schlussszene wie bei Knight Squad S01E09 stoppt die Serienanalyse nicht mehr
  durch einen Bildzeitpunkt hinter dem letzten Frame.

## 0.3.5 — 2026-10-29

### Behoben

- Der lokale Gate-Proxy darf die geschützten Dashboard-Aktionen ausführen.
  Entfernen, Umbenennen und die übrigen Verwaltungsbuttons funktionieren damit
  auch ohne ein Token im Browser sichtbar zu machen.

### Verbessert

- Die Jobliste zeigt jetzt Warteschlangenposition, lesbaren Seriennamen,
  Live-Fortschritt und Job-/Gesamt-ETA aus den lokalen Progress-Logs.

## 0.3.4 — 2026-10-29

### Behoben

- ComfyUI- und lokales-LLM-Aufträge haben keine künstliche Laufzeitgrenze mehr.
  Abbruch erfolgt nur bei einem tatsächlichen Backend-Fehler oder auf Nutzeraktion.
- Der Webstart prüft und startet den NAS-lokalen llama.cpp-Dienst wieder. Das
  vorhandene GGUF wird verwendet; der vollständige Projektstart lädt ein
  fehlendes Modell fortsetzbar nach.
- Ein Serienimport startet danach automatisch einen sichtbaren, resumierbaren
  Ablauf aus Szenenerkennung, Transkription und semantischer Analyse.

### Neu

- „Serien verwalten“ enthält für importierte Serien Umbenennen, Analyse starten
  und einen sichtbaren Startknopf für das lokale LLM.

## 0.3.3 — 2026-10-29

### Neu

- Die SerienAI-Jobliste orientiert sich nun an ASMRAI: Wartende
  Episode-Jobs lassen sich mit ↑/↓ umsortieren oder vorziehen. Die
  Reihenfolge wird vom Worker tatsächlich verwendet, nicht nur angezeigt.
- Beendete Serienimporte, Pipeline-Jobs und CLI-Läufe haben jeweils eine
  sichere Entfernen-Aktion. Laufende und wartende Jobs bleiben geschützt.

## 0.3.2 — 2026-10-29

### Neu

- Die Jobliste bietet jetzt wie ASMRAI konkrete, sichere Aktionen: laufende
  Serienimporte lassen sich nach der aktuellen Datei abbrechen; fehlgeschlagene
  Episode-Jobs können erneut eingeplant oder aus dem Verlauf entfernt werden.
- Jeder Import besitzt einen eigenen Hintergrundjob inklusive Datei- und
  Fortschrittsanzeige. Mehrere Serien lassen sich daher gleichzeitig verwalten.

## 0.3.1 — 2026-10-29

### Behoben

- „Serien hinzufügen“ heißt nun „Serien verwalten“. Die Ansicht bietet
  einen sicheren Wiederholungsimport sowie das Umschalten der aktiven Serie.
- Ein laufender Serienimport bleibt sichtbar in Jobs, inklusive Datei- und
  Fortschrittszähler. Ein zweiter Importversuch erklärt nun den Konflikt,
  statt irreführend als allgemeiner Importfehler zu erscheinen.
- Der Job-Knopf oben rechts ist dauerhaft sichtbar und zeigt auch bei keiner
  aktiven Aufgabe ausdrücklich `0 Jobs`.

## 0.3.0 — 2026-10-28

### Verbessert

- Renderblockierungen erscheinen nicht mehr im globalen Dashboard-Hinweis,
  sondern ausschließlich bei den Jobs.
- Neue Ansicht „Serien hinzufügen“ erkennt die lokalen Ordner unter
  `Series_Source`, zeigt deren Videoanzahl und importiert sie nur nach Auswahl.
- Serienauswahl enthält die Anzahl importierter Folgen; die Übersicht zeigt
  die Gesamtzahl importierter Serien.
- Ein lokaler LLM-Start kann angefordert werden, damit Episodenfehler durch
  einen nicht laufenden llama.cpp-Dienst nicht still bleiben.

## 0.2.9 — 2026-10-26

### Geändert

- Die Renderansicht bietet eine admin-geschützte Aktion zum Leeren der
  SeriesAI-Renderwarteschlange und des Job-Verlaufs. Bereits erzeugte Dateien,
  Trainingsmaterial und importierte Folgen bleiben erhalten.

## 0.2.8 — 2026-10-26

### Behoben

- Blockierte beziehungsweise hängende Render-Warteschlangen erscheinen jetzt
  auch in der gemeinsamen Jobliste; zuvor zeigte diese ausschließlich
  Episode-Pipeline- und Terminaljobs.
- Die Rendermeldung wird durch genau einen Dashboard-Refresh gesetzt. Dadurch
  kann kein zweiter Timer sie unmittelbar wieder ausblenden.

## 0.2.7 — 2026-10-26

### Behoben

- Die Renderanzeige beobachtet nicht mehr ihre eigenen DOM-Änderungen; dadurch
  entsteht keine Endlosschleife mit fortlaufendem Neuladen.
- Geschlossene Bereiche bleiben geschlossen und werden nicht mehr automatisch
  im Drei-Sekunden-Takt geöffnet.

## 0.2.6 — 2026-10-26

### Verbessert

- Der lokale Qwen-Visionserver startet mit mindestens 1024 Bild-Token. Das folgt der Laufzeitwarnung des Modells und verbessert die visuelle Zuordnung kleiner ASMR-Handlungen.

## 0.2.5 — 2026-10-26

### Behoben

- Die dynamische Dashboard-Seite wird mit `Cache-Control: no-store`
  ausgeliefert. Browser erhalten nach einem Koordinator-Update keine alte
  Inline-JavaScript-Version mehr, die den Status auf „Verbinde …“ festhalten
  kann.

## 0.2.4 — 2026-10-25

### Geändert

- SeriesAI verwendet die vom Nutzer bereitgestellte eigenständige portable
  ComfyUI unter `../ComfyUI/ComfyUI`. Die API bleibt auf den ausschließlich
  für SeriesAI vorgesehenen Loopback-Port `127.0.0.1:8189` festgelegt.
- `run_seriesai_comfyui.bat` startet genau diese Instanz VRAM-schonend und
  nur lokal; andere ComfyUI-Startprofile bleiben unverändert.

## 0.2.3 — 2026-10-25

### Behoben

- Ist die private ComfyUI noch nicht verfügbar, bleibt die Render-Warteschlange
  unverändert erhalten. Der Worker beansprucht und verwirft in diesem Zustand
  keinen weiteren Shot und setzt automatisch fort, sobald `127.0.0.1:8189`
  antwortet.
- Dashboard und Status nennen diesen Zustand ausdrücklich als Warten auf die
  private SeriesAI-ComfyUI statt als fehlgeschlagenen Render.

## 0.2.2 — 2026-10-24

### Geändert

- SeriesAI verwendet nur noch seine private ComfyUI-Installation unter
  `runtime/comfyui/ComfyUI` und den ausschließlich dafür reservierten lokalen
  Port `127.0.0.1:8189`.
- Start- und Worker-Prüfungen erkennen nur noch den zu diesem Pfad und Port
  passenden SeriesAI-Prozess. ComfyUI-Instanzen anderer Projekte werden weder
  übernommen noch blockieren sie den SeriesAI-Start.
- ComfyUI-Ausgaben und Fehlerprotokoll liegen projektlokal unter
  `runtime/comfyui` beziehungsweise `runtime/logs/comfyui.log`.

## 0.2.1 — 2026-10-24

### Behoben

- Die zentrale Render-Statusanzeige verwendet nun ihren eigenen sicheren
  Text-Encoder. Sie bleibt bei blockierter Queue auch während jeder
  Hintergrundaktualisierung auf **Blockiert** sichtbar.

## 0.2.0 — 2026-10-24

### Verbessert

- Neues Jobs-Tab nach dem Bedienmuster von MusicAI und ASMRAI: vereinheitlichte
  Ansicht für Pipeline- und CLI-Jobs mit Filtern für laufende, wartende,
  fertige und fehlgeschlagene Einträge sowie einsehbaren CLI-Logs.
- Der Job-Schalter oben öffnet direkt die Jobs-Ansicht statt das Terminal.
- Fehlerdiagnosen liegen in der Jobs-Ansicht als einklappbarer Verlauf und
  überlagern die operative Übersicht nicht mehr.
- Die Renderblockierung wird aus einem gemeinsamen Statusmodell dargestellt;
  konkurrierende Aktualisierungen können ETA und Warnung nicht mehr kurz
  ausblenden.

## 0.1.9 — 2026-10-22

### Behoben

- Der NAS-Pool startet SeriesAI nun als reines Dashboard ohne Modell-Downloads,
  LLM oder Render-Worker. Dadurch kann ein abgebrochener Vision-Download den
  öffentlichen Start nicht mehr blockieren.
- Ein alter Start-Lock wird nur dann kontrolliert zurückgewonnen, wenn sein
  nachweislich zu SeriesAI gehörender Prozess seit mindestens zwei Minuten
  kein Dashboard mehr bereitstellt. Aktive Instanzen bleiben geschützt.

## 0.1.8 — 2026-10-21

### Behoben

- Der Job-Schalter im Kopf bleibt bei einer blockierten Render-Warteschlange
  konsistent auf **„Render blockiert“**, statt sich im Aktualisierungstakt
  mit dem überholten Hinweis auf den laufenden Job abzuwechseln.

## 0.1.7 — 2026-10-21

### Behoben

- Eine nicht erreichbare ComfyUI-API oder ein festgefahrener Render-Shot wird
  im Dashboard nun als **blockiert** ausgewiesen. Die frühere, irreführende
  Render-ETA wird in diesem Zustand nicht mehr angezeigt.
- Die Jobanzeige oben und die Render-Warteschlange zeigen den Blockierungsgrund
  statt den Job fälschlich als aktiv zu präsentieren.

## 0.1.6 — 2026-10-19

### Behoben

- Ein expliziter Dashboard-Job repariert fehlende lokale NumPy- und
  Szenenerkennungs-Abhängigkeiten in der tatsächlich verwendeten NAS-Umgebung.
  Seine vollständige Pip-Ausgabe bleibt in der Job-Historie nachvollziehbar.

## 0.1.5 — 2026-10-19

### Behoben

- Die Job-Verwaltung lädt keine optionale Szenenerkennungs-Bibliothek mehr
  beim Öffnen des Dashboards. Dadurch bleiben Terminal, Befehlsliste und
  Job-Historie bedienbar, auch wenn eine Produktionsabhängigkeit noch fehlt.
- Fehlende Stimmen-Abhängigkeiten liefern eine konkrete Installationsmeldung
  statt einen abgebrochenen Proxy-Aufruf.
- Die aktive Jobanzeige oben rechts ist nun eine Schaltfläche und öffnet direkt
  die Terminal-Ansicht mit der vollständigen Job-Historie und Live-Ausgabe.

## 0.1.4 — 2026-10-19

### Behoben

- Optionale Audio-/ML-Abhängigkeiten werden erst beim tatsächlich benötigten
  Vertonungsschritt geladen. Ein fehlendes `numpy` kann damit nicht mehr den
  Start des Coordinators oder des Dashboards blockieren oder eine Fehlerschleife
  in der Episodenwarteschlange auslösen.

## 0.1.3 — 2026-10-18

### Behoben

- Der Projektstarter akzeptiert jetzt den vom All-for-One-Launcher verwendeten
  Aufruf `start.py serve --yes`. Zuvor beendete sich SeriesAI wegen unbekannter
  Argumente, bevor das Dashboard starten konnte.

## 0.1.2 — 2026-10-18

### Behoben

- Dashboard-Pfadparameter werden nicht mehr als frei editierbare Textfelder
  angezeigt. Stattdessen erfolgt die Auswahl über einen integrierten NAS-Datei-
  beziehungsweise Ordnerdialog.
- Der Server akzeptiert bei Dashboard-CLI-Jobs ausschließlich Pfade innerhalb
  der lokalen SeriesAI-NAS-Projektfreigabe. Direkte oder manipulierte Anfragen
  auf lokale PC-Laufwerke werden abgewiesen.

## 0.1.1 — 2026-10-17

### Behoben

- Remote-Renderworker halten einen aktiven Shot jetzt während langer ComfyUI-
  Renderläufe und MP4-Uploads per Heartbeat aktiv. Der Coordinator gibt ihn
  dadurch nicht mehr nach dem Worker-Timeout fälschlich erneut frei.
- Die zwei Transkriptions-Backend-Angaben werden beim Laden der Konfiguration
  auf Gleichheit geprüft. Die Standardkonfiguration verwendet konsistent
  `faster_whisper`.

### Verbessert

- Anwendungs- und Fehlerlogs rotieren nun bei 10 MiB (fünf Sicherungen) und
  enthalten Prozess- und Thread-Kontext.
- Renderfehler enthalten vollständige Python-Stacktraces in `logs/errors.log`.

## 0.1.0

- Erste lokale, fortsetzbare Series-Brain- und Render-Queue-Grundlage.
