# Projektvorgaben: Self-hosted Voice Assistant

Diese Datei ist die kanonische Projektvorgabe für Coding Agents. Sie gilt für das gesamte Repository. Die alternative Mistral-Vibe-Konfiguration in `.vibe/agents/voice-assistant.toml` verweist ebenfalls auf diese Datei.

## Ziel und Ist-Stand

- **Bridge-Server:** FastAPI ohne Pipecat, Betrieb über Docker Compose. Der aktuelle Transport ist **WebSocket** (`/api/ws`) mit PCM16-Audio. WebRTC/aiortc ist nur Roadmap.
- **Satellit:** ESPHome auf reSpeaker XVF3800 + XIAO ESP32-S3, Wake Word on-device mit microWakeWord, WebSocket zur Bridge. Build und Flash erfolgen über den HA ESPHome Builder; die Erstinstallation kann per USB erfolgen.
- **Home Assistant:** Ein sichtbares HA-Device mit Sensoren, Parametern, Diagnose sowie nicht voice-bezogenen Media- und LED-Integrationen über die native ESPHome-API. Die HA-Voice-Assistant-Pipeline bleibt verboten.
- **ReSpeaker-Referenz:** Ausschließlich `https://github.com/formatBCE/Respeaker-ESPHome-integration`, derzeit Release `2026.12.6`. Ältere oder eingefrorene ReSpeaker-Repositories dürfen nicht mehr referenziert werden.

## Verbindliche Architektur

- Die Bridge ist ein reines Audio-Relay: kein eigenes STT/TTS, keine Bot-Logik und kein VAD. STT, Turn-Detection, LLM, TTS und Tools kommen vollständig aus der Mistral-Voice-Agents-Session.
- Die Session nutzt ein Custom Audio Interface mit PCM16 mono und 48 kHz in beide Richtungen. Die Bridge resampelt 16 kHz Uplink → 48 kHz und 48 kHz Agent-Audio → konfigurierbaren Downlink, standardmäßig 24 kHz.
- Kein Pipecat im Server oder in der Firmware. Keine MCP-Funktionalität im Server oder in der Firmware; Tools/MCP liegen ausschließlich am Mistral Studio Agent.
- Die native HA-API ist nur für Nicht-Voice-Funktionen erlaubt: Geräteverwaltung, Sensoren, Schalter, Parameter, Diagnose, Media Player und LED-Steuerung. Wake Word und Mistral-Bridge müssen auch ohne HA-API funktionieren.
- Verboten sind `voice_assistant:`-Komponenten und -Trigger, `voice_assistant.start/stop`, HA-Assist-Fallback, HA-STT/TTS/Intent-Verarbeitung, Audio-Streaming zu HA und voice-bezogene HA-Events. Die globale Variable `voice_assistant_phase` sowie historische Script-IDs dürfen weiterhin die lokale LED-Zustandsmaschine steuern.
- Der Wake Word startet ausschließlich `va_bridge.start`. Vor der Erkennung findet kein Audio-Streaming statt. Eine WebSocket-Verbindung entspricht einer Conversation.
- `tool_call_started`/`tool_call_ended` steuern die Session-Lebensdauer mit: Der Follow-up-Timer pausiert während aktiver Tool-/MCP-Aufrufe und startet erst bei `listening`/`idle` ohne aktive Tools erneut. `MAX_SESSION_DURATION_MS` bleibt als hartes Limit wirksam.
- Wake-Word-, Stop- und Barge-in-Logik nicht im Rahmen fremder Tasks umbauen. Bestehende funktionierende Transporte und Session-Fixes nicht zurückbauen.
- Durchgehendes Streaming und Streaming Playback haben Priorität; einen funktionierenden Transport nicht ohne ausdrücklichen Auftrag umbauen.

## ReSpeaker-Packages und Editor-Grenze

- `firmware/xvf3800-bridge.yaml` ist die eine Device-Datei im HA ESPHome Editor. `esphome`, `esp32`, `wifi`, `logger`, `ota`, `api`, `i2c` und `psram` bleiben dort direkt editierbar.
- Nicht als Komplett-Package importieren: `packages/xvf3800/base.yaml`, `config/common/respeaker-xvf-satellite-base.yaml`, `packages/core/voice-assistant.yaml`, `packages/core/media-player.yaml`, `packages/core/timers-alarm.yaml`, `packages/xvf3800/voice-assistant.yaml` und `packages/xvf3800/timers-alarm.yaml`.
- Direkt aus der einheitlichen Referenz stammen nur `packages/core/base.yaml`, `packages/xvf3800/hardware.yaml` und `packages/xvf3800/leds.yaml`.
- Die Package-Reihenfolge ist verbindlich: `core_base` → `hardware` → `bridge_base` → `bridge_hardware` → `leds` → `leds_remove` → `leds_bridge` → `bridge` → `bridge_wake`.
- `bridge-hardware.yaml` ergänzt den Mixer-Eingang `va_bridge_mixing_input` und den Resampler `va_bridge_resampling_speaker`. Die Referenz-Hardware enthält keinen Bridge-Eingang.
- `leds-remove.yaml` muss vor `leds-bridge.yaml` geladen werden. Es entfernt Timer-Skripte sowie die ursprünglichen LED-Dispatcher; das folgende Package legt die voice- und timerfreien Varianten neu an. Niemals Timer-IDs oder Platzhalter-Stubs ergänzen, nur um die Original-LED-Datei unverändert zu übernehmen.
- `bridge-wake.yaml` kommt nach `bridge.yaml`. Die `va_bridge`-Quelle benötigt weiterhin `path: firmware/components`.
- Vor Imports IDs und Abhängigkeiten prüfen: keine doppelten IDs, keine verbotenen Voice-Abhängigkeiten und keine Platzhalter für Audio, Session-Lifecycle, Timer oder HA-Bereitschaft.

## Home-Assistant-Integration

- Die API verwendet Verschlüsselung mit `api_key` aus der lokalen `secrets.yaml`. Dieser Schlüssel ist nicht `MISTRAL_API_KEY` und darf nie committed werden.
- Sichtbar sollen insbesondere Microphone Mute, Firmware Version, DSP Status, ASR Output Gain, AGC Max Gain, Output Gain, DSP Route, Voice Direction, Reflash DSP Firmware, Mute-/Wake-Sound, WiFi-Signal und weitere Diagnosewerte sein.
- Sinnvolle Bridge-Entitäten sind „Mistral Bridge connected“, „Mistral Bridge phase“ und „Stop Mistral conversation“.
- Beam Lock, Wake-Word-Sensitivität, Media Player/Sendspin sowie LED Ring Light, Effekte und Farbpresets sind Nicht-Voice-Funktionen und dürfen verwendet werden, wenn alle Abhängigkeiten aufgelöst sind.
- Media-Automationen müssen an den Bridge-Zustand gekoppelt bleiben, niemals an `voice_assistant.is_running` oder `timer_ringing`.
- Die HA-API ist nicht für die Voice-Bereitschaft erforderlich. WiFi- und Bridge-Zustand steuern `init_in_progress`, `voice_assistant_phase`, LEDs und microWakeWord; API-Client-Connect/Disconnect darf diese Voice-Zustände nicht überschreiben — niemals `voice_assistant.start`.

## Timer, Alarm und Snooze

- Die Originalimplementierung wird nicht übernommen, weil sie HA-Voice-Trigger und Voice-Events benötigt.
- Die verbindliche Architekturempfehlung steht in `docs/timers-alarm-recommendation.md`: externe, persistente Planung über native HA-Helfer und Automationen, Angesteuerung über Tools/Connectoren am Mistral Studio Agent.
- Ein Skill darf Bedienungswissen enthalten, ersetzt aber weder einen Scheduler noch ein Tool. Keine Timer- oder Alarm-Funktion allein vom LLM, von einer laufenden Voice-Session oder von der Bridge abhängig machen.

## Konfiguration und Betrieb

- Server-Env-Vars gemäß `.env.example`: `MISTRAL_API_KEY`, `MISTRAL_AGENT_ID`, optional `MISTRAL_VOICE_ID`, optional `MISTRAL_AGENT_VERSION`, Host/Port, Timeouts und Log-Level.
- Firmware-Secrets lokal in `secrets.yaml`: WiFi, OTA-Passwort, `bridge_token` und `api_key`. Niemals echte Secrets committen.
- Die Satelliten-Authentifizierung erfolgt über `Authorization: Bearer <bridge_token>`, nicht über die WebSocket-URL. Legacy-Query-Token sind nur für die Migration zugelassen; Query- und Bearer-Werte müssen in Logs redigiert werden.
- Python 3.12; Installation immer mit `python3 -m pip install ...` in venv oder Docker.
- Serverstart: `docker compose up`; Healthcheck `/health` inklusive `agent_reachable`.
- Manueller Smoke-Test: `scripts/verify_voice_agent.py`.
- Firmware ausschließlich im HA ESPHome Builder kompilieren; keinen lokalen ESPHome-Firmware-Build voraussetzen. `esphome config` und `esphome compile --only-generate` sind erlaubte statische Prüfungen und ersetzen keinen Builder-Compile.

## Netzwerk

- Satellit → Docker-Host: TCP `BRIDGE_PORT`, Default **8000**; Return Traffic bei stateful Firewall automatisch erlauben. Für WebSocket kein UDP und kein TURN zwischen den Zonen.
- Satellit → Home Assistant: TCP **6053** oder konfigurierter API-Port für die native API; mDNS/DNS-Discovery optional.
- Bridge → Internet: ausgehender Zugriff auf Mistral-API und LiveKit-Media-Infrastruktur.
- Build-, OTA-, HA-API- und Bridge-Regeln getrennt dokumentieren. Bei späterem WebRTC UDP/TURN gesondert überarbeiten.

## Dokumentation und Abnahme

- Bei Unsicherheit zuerst die Mistral-Voice-Agents-Doku, ESPHome-Doku und das einheitliche ReSpeaker-Repository konsultieren; Fundstelle nennen, nicht raten.
- Bestehende funktionierende Teile nicht neu bauen; Änderungen als Differenz zum Ist-Stand beschreiben.
- Abnahme: HA-Device mit vorgesehenen Nicht-Voice-Entitäten online, keine HA-Voice-Pipeline, Wake Word erzeugt `starting session` und `websocket connected`, Audio läuft ausschließlich über die Bridge zum Mistral Agent, LED- und Diagnosefunktionen ohne doppelte IDs. Wake Word, Bridge-Status und LED-Steuerung müssen auch bei getrennter HA-API korrekt bleiben.
- Statische Prüfungen müssen YAML, Package-Reihenfolge, IDs und das Fehlen verbotener Voice-/Timer-Komponenten abdecken.
- Nicht ausgeführte Firmware-Compiles und Hardwaretests ausdrücklich als offen kennzeichnen.

## Git und Delivery

- Neue Änderungen fokussiert direkt auf `main` committen und pushen; keine neuen PRs oder `vibe/`-Task-Branches erstellen.
- Vor dem Commit Diff und Secrets prüfen, relevante Tests ausführen und nicht ausgeführte Builder-/Hardwaretests ausdrücklich offen benennen.

## Mistral Vibe

- Vibe lädt `AGENTS.md` für vertrauenswürdige Projektordner automatisch in den Systemprompt. Der alternative Agent wird mit `vibe --agent voice-assistant` gestartet; `.vibe/agents/voice-assistant.toml` verweist auf diese Datei und behält mit `system_prompt_id = "cli"` den Standardprompt bei.
- Kein nicht unterstütztes `instructions`-Feld in der Agent-TOML verwenden: Vibe 2.9.4 ignoriert unbekannte Felder still. Projektbezogene Vibe-Konfiguration nur nach dem Trust-Dialog verwenden und kanonische Vorgaben ausschließlich hier ändern, statt parallele Regelsammlungen zu pflegen.
- Doku: `https://docs.mistral.ai/vibe/code/cli/agents` und `https://docs.mistral.ai/vibe/code/cli/configuration`.
