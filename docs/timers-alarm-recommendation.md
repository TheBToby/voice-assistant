# Empfehlung: Timer, Alarm und Snooze mit dem Mistral Voice Agent

## Kurzempfehlung

**Nicht als alleiniges Skill im Voice Agent implementieren.** Ein Skill kann dem Modell Verfahren und Formulierungen erklären, aber er ist kein zuverlässiger Scheduler. Timer und Wecker müssen von einem persistenten externen System gespeichert und ausgelöst werden.

Für die aktuelle Architektur ist die beste Lösung:

1. Der gespeicherte **Mistral Studio Voice Agent** erhält eng begrenzte Tools für `create_timer`, `list_timers`, `cancel_timer`, `set_alarm`, `cancel_alarm` und optional `snooze_alarm`.
2. Diese Tools werden vorzugsweise als **serverseitiger Workspace-Connector** am gespeicherten Agent konfiguriert. Die Bridge und die Firmware bleiben frei von MCP und Bot-Logik.
3. Die fachliche Zeitplanung liegt in **Home Assistant**: native `timer`-Helfer für Countdowns sowie `input_datetime`, `input_boolean` oder `schedule` für Wecker. Automationen verwenden native Trigger wie `timer.finished` oder `time`.
4. Das Auslösen erfolgt unabhängig von einer gerade offenen Voice-Session. Eine lokale, bereits vorhandene Audiodatei wird über den Nicht-Voice-Media-Player abgespielt; optional geht eine mobile Benachrichtigung heraus.
5. Ein Skill ist höchstens eine zusätzliche Anleitung für die Tool-Benutzung. Er ersetzt kein Tool, keinen Connector und keinen Scheduler.

## Warum ein serverseitiger Connector am Studio Agent passt

Die Voice-Agents-Doku unterscheidet serverseitige Tools und clientseitige Funktionen:

- **Serverseitige Connectoren** laufen auf Mistral-Seite und können am gespeicherten Agent gespeichert werden. Die vorhandene Bridge startet diesen Agent über `agent_id`; damit sind keine MCP- oder Tool-Handler im FastAPI-Server oder in der Firmware nötig.
- **Clientseitige Funktionen** benötigen einen Handler in der aufrufenden Anwendung. Die Deklaration allein genügt nicht. Die aktuelle Bridge registriert keinen solchen Handler; ein nur am Agent gespeicherter Client-Tool würde daher als `unhandled_tool` fehlschlagen.
- Ein allgemeiner Agent-Skill lädt Anweisungen bei Bedarf. Er führt keine zeitgesteuerte Aktion aus, wenn keine Session läuft, und ist keine Persistenz- oder Scheduling-Schicht.

Für Produktion sollte der Connector nicht uneingeschränkt auf alle HA-Aktionen zugreifen. Bevorzugt ist ein kleiner eigener Service oder ein Connector mit einer Allowlist genau der benötigten Timer-/Alarm-Aktionen. Der HA-MCP-Connector ist eine mögliche Implementierung, aber seine Freigaben müssen bewusst begrenzt werden.

## Fachliche Abbildung in Home Assistant

| Funktion | Native HA-Basis | Tool-Vertrag des Voice Agent |
|---|---|---|
| Countdown starten | `timer`-Helfer und `timer.start` | Dauer, optionaler Name; Rückgabe von Timer-ID und Endzeit |
| Countdowns anzeigen | Zustand und Attribute der `timer`-Entitäten | `list_timers` mit verbleibender Zeit |
| Countdown abbrechen | `timer.cancel` | Stabile Timer-ID statt freiem Text |
| Einmaliger Wecker | `input_datetime` plus `input_boolean` und native `time`-Automation | Datum/Zeit mit Zeitzone, Aktivierungsstatus |
| Wiederkehrender Wecker | `schedule`-Helfer | Wochentage und Uhrzeit als strukturierte Werte |
| Snooze | Neuer persistenter Zielzeitpunkt im Scheduler | Timer-/Alarm-ID und Snooze-Dauer |

Die Helfer werden über die HA-Oberfläche oder deren Config-Flow/Collections angelegt, nicht als YAML-Template-Sensoren. Für einen alarmkritischen Wecker sind persistente `input_datetime`-/`schedule`-Werte und eine Automation geeigneter als ein flüchtiger Countdown im LLM oder in einer Voice-Session. Beim Neustart muss insbesondere geprüft werden, welche aktiven Countdowns der gewählte Scheduler wiederherstellt.

## Auslösen ohne HA-Voice-Pipeline

Die Automationen nutzen ausschließlich Nicht-Voice-Funktionen:

- nativer Trigger `timer.finished` für Countdowns;
- nativer `time`-Trigger für Wecker;
- vorhandener ESPHome-Media-Player für eine lokale Datei wie `timer_finished.opus`;
- optional `notify.send_message` an eine mobile `notify.*`-Entität;
- optional die vorhandene LED-Ring-Light für einen Nicht-Voice-Effekt.

Dabei werden **keine** `voice_assistant:`-Trigger, `timer_ringing`-Voice-Globals, HA-STT/TTS, Assist-Intents oder Voice-Events verwendet. Die Original-Packages `core/timers-alarm.yaml`, `xvf3800/timers-alarm.yaml` und die timerabhängigen Teile von `xvf3800/leds.yaml` bleiben ausgeschlossen.

Für die erste Umsetzung reicht ein vorproduzierter Signalton. Dynamisch gesprochener Text darf nicht über HA-TTS erzeugt werden. Falls später Mistral-Audio für Benachrichtigungen verwendet werden soll, braucht es einen separaten, eng begrenzten Nicht-Voice-Benachrichtigungsweg mit extern erzeugter Audiodatei; die aktuelle Wake-Word-/Conversation-Verbindung ist dafür nicht vorgesehen.

## Snooze und lokale Stop-Wörter

**Phase 1:** Snooze und Abbruch erfolgen über denselben Tool-Connector in einer neuen Conversation oder direkt in HA/mobile. Das ist einfach und vermeidet eine Scheinlösung im Satelliten.

**Phase 2, nur bei besonderem Bedarf:** Ein lokaler Alarm-Ringer kann eigene Stop-/Snooze-Modelle erhalten. Dafür braucht er einen ausdrücklich Nicht-Voice-Alarmzustand über die native API, eine persistente Zielzeit und eine eigene Zustandsmaschine. Diese darf nicht an `voice_assistant`-Events oder die Conversation gekoppelt werden. Ohne diese eigenständige Umsetzung bleiben lokale Stop-/Snooze-Wörter weg.

## Empfohlene Umsetzungsschritte

1. Einen eng begrenzten Scheduler-/Connector-Vertrag mit stabilen IDs, Zeitzone, Fehlerfällen und Rückgabewerten festlegen.
2. Zuerst einen einzelnen Countdown mit nativem `timer`-Helfer und `timer.finished`-Automation umsetzen.
3. Danach Listen/Abbruch und mehrere Timer mit eindeutigen IDs ergänzen.
4. Persistente Wecker über `input_datetime`/`schedule` und native Zeit-Automationen ergänzen.
5. Lokale Signaltöne und mobile Benachrichtigung testen; erst danach optionale LED-Anzeigen und Snooze umsetzen.
6. Erst wenn all das ohne Voice-Events funktioniert, prüfen, ob ein Agent-Skill die Tool-Bedienung sinnvoll ergänzt.

## Abnahme

- Timer und Wecker überleben das Ende der Voice-Session und einen Neustart des Agent-Prozesses entsprechend der Persistenz des gewählten Schedulers.
- Das Auslösen funktioniert ohne offene WebSocket-Conversation und ohne HA-Voice-Pipeline.
- `list_timers` und Abbruch verwenden stabile IDs und melden Fehler verständlich zurück.
- Der Signalton läuft über den vorhandenen Nicht-Voice-Media-Player; optional funktioniert die mobile Benachrichtigung.
- Im Firmware- und HA-Stand gibt es keine `voice_assistant:`-Komponente, keine Voice-Timer-Events und keine Timer-Platzhalter-IDs.
- Zeitzone, Sommerzeit, Neustart, mehrere gleichzeitige Timer, Snooze und nicht erreichbarer Satellit sind getestet.

## Quellen

- Mistral Voice Agents, Tools und clientseitige/serverseitige Ausführung: `https://docs.mistral.ai/studio/audio/voice-agents/tools`
- Mistral Agents, Skills als on-demand Anweisungen: `https://docs.mistral.ai/studio/agents/learn/agent/skills`
- Einheitliche ReSpeaker-Referenz und bisherige Timer-Abhängigkeiten: `https://github.com/formatBCE/Respeaker-ESPHome-integration`
