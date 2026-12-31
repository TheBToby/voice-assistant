# Self-hosted Voice Assistant — Mistral Studio Voice Agent + ESP32-S3 Satellit

Ein Echtzeit-Voice-Assistant aus zwei Komponenten:

1. **Bridge-Server** (Python/FastAPI, Docker): nimmt Audio vom Satelliten per
   WebSocket entgegen und reicht es an eine **Mistral Voice Agents Session**
   weiter (`client.audio.sessions.init` mit deinem gespeicherten Studio-Agent
   als Custom Audio Interface). STT, Turn-Detection, LLM, TTS und Tools/MCP
   laufen komplett serverseitig bei Mistral; die Bridge resampelt nur
   (16 kHz ↔ 48 kHz SDK-Format ↔ 24 kHz Downlink) und streamt die Audio-
   Antwort zurück. Kein Pipecat, keine eigene STT/TTS/VAD-/Turn-/Bot-Logik.
2. **Satelliten-Firmware** (ESPHome): reSpeaker XVF3800 + XIAO ESP32-S3, mit
   On-Device-Wake-Word (microWakeWord) und WebSocket-Verbindung zur Bridge.
   Gebaut und per OTA übertragen über den ESPHome Device Builder in Home
   Assistant. Die verschlüsselte native ESPHome-API stellt das HA-Device mit
   Sensoren, Parametern, Diagnose, Media-Playern und LED-Steuerung bereit.
   Sie wird **nicht** für eine HA-Voice-Assistant-Pipeline, HA-STT/TTS oder
   Voice-Audio-Streaming verwendet; die Conversation läuft ausschließlich über
   `va_bridge` und die Docker-Bridge.

```
Satellit (ESP32-S3)              Bridge-Server (Docker)                  Mistral
┌──────────────────┐   WebSocket   ┌──────────────────────────┐   LiveKit/HTTPS ┌─────────────────────┐
│ microWakeWord    │ ────────────▶ │ SatelliteAudioInterface  │ ──────────────▶ │ Voice Agents Session│
│ (Okay Nabu)      │  PCM16 16 kHz │ (Resample 16k → 48k)     │   PCM16 48 kHz  │ dein Studio-Agent:  │
│                  │ ◀──────────── │        │                 │ ◀────────────── │ STT → LLM → TTS     │
│ LEDs, Sounds     │  PCM16 24 kHz │        ▼                 │               │ inkl. Tools/MCP     │
│ XVF3800 DSP/AEC  │               │ Voice Agents Session     │               │ (serverseitig)      │
└──────────────────┘               │ (Events: Phasen, Barge-in)│               └─────────────────────┘
                                   └──────────────────────────┘
```

## Inhalt

- [Schnellstart](#schnellstart)
- [Schritt 1: Mistral Voice Agent einrichten](#schritt-1-mistral-voice-agent-einrichten)
- [Schritt 2: Bridge-Server starten](#schritt-2-bridge-server-starten)
- [Schritt 3: Firmware bauen und flashen](#schritt-3-firmware-bauen-und-flashen)
- [Home Assistant: Device und Abnahme](#home-assistant-device-und-abnahme)
- [Projektvorgaben und Mistral Vibe](#projektvorgaben-und-mistral-vibe)
- [Timer und Alarm](#timer-und-alarm)
- [Konfiguration: Env-Variablen](#konfiguration-env-variablen)
- [Netzwerk / Firewall zwischen den Zonen](#netzwerk--firewall-zwischen-den-zonen)
- [Testen](#testen)
- [Satellit↔Bridge-Protokoll](#satellitbridge-protokoll)
- [Roadmap: WebRTC-Transport](#roadmap-webrtc-transport)
- [Bewusste Abweichungen und Grenzen](#bewusste-abweichungen-und-grenzen)

## Schnellstart

```bash
# 1. Repo klonen, Bridge-Secrets setzen (nie committen!)
cp .env.example .env        # MISTRAL_API_KEY + MISTRAL_AGENT_ID eintragen

# 2. Bridge starten
docker compose up -d
curl http://localhost:8000/health
# -> {"status": "ok", ..., "agent_reachable": true}

# 3. Firmware-Secrets lokal anlegen (nicht committen):
cp firmware/secrets.yaml.example firmware/secrets.yaml
# WiFi, OTA, bridge_token, api_key und sendspin_pairing_code eintragen.
# api_key: openssl rand -base64 32

# 4. Firmware: firmware/xvf3800-bridge.yaml im HA ESPHome Device Builder
#    anlegen (Details unten), Substitutionen anpassen, im Builder kompilieren
#    und zunächst per USB, danach per OTA flashen.
```

## Schritt 1: Mistral Voice Agent einrichten

Die Bridge arbeitet mit einem **gespeicherten Mistral Studio Voice Agent**
(Studio → Build → Agents): Ein Agent mit STT-, LLM- und TTS-Konfiguration,
Instructions, Tools/MCP-Connectoren und Turn-Verhalten, der über die
**Audio-API** des SDKs erreichbar ist (`client.audio.agents`, Sessions via
`client.audio.sessions.init(agent_id=...)`). Die Classic Agents API
(`/v1/agents/completions`, IDs im Format `ag_<hex>`) und das Agents-SDK-
Deployment-System sind **nicht** der richtige Weg — dein Studio Voice Agent
ist dort unsichtbar.

**Die Agent-Konfiguration wird zentral in Mistral Studio gepflegt und
versioniert** (Modelle, Voice, Instructions, Tools/MCP, Turn-Verhalten).
Der Server startet Sessions immer von der neuesten Version; nur wenn
`MISTRAL_AGENT_VERSION` explizit gesetzt ist, wird eine bestimmte Version
gepinnt. Session-overrides (z. B. `MISTRAL_VOICE_ID`) gelten nur für die
jeweilige Session und verändern den gespeicherten Agenten nicht. Standardmäßig
setzt `BARGE_IN=false` zusätzlich `turn.allow_interruptions=false` pro Session;
erst `BARGE_IN=true` erbt wieder die Turn-Konfiguration des gespeicherten
Agenten.

1. **Agent in Mistral Studio anlegen/prüfen** (Build → Agents): STT-Modell
   (z. B. Voxtral 3 realtime, ggf. `language: "de"` statt Auto-Detect),
   LLM, TTS-Stimme, Instructions, Turn-Verhalten (`allow_interruptions`)
   und MCP-Connectoren (z. B. Home Assistant MCP als Connector-Tool —
   Mistral führt sie serverseitig aus, die Bridge braucht keinen MCP-Client).
   Notiere die **Agent-ID** (UUID-Format).
2. **Erreichbarkeit verifizieren** (Smoke-Test, Details unter [Testen](#testen)):

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   python3 -m pip install "mistralai[voice-agents]"
   MISTRAL_API_KEY=... MISTRAL_AGENT_ID=... python3 scripts/verify_voice_agent.py
   # -> "OK: Agent sichtbar -> <id> | <name>"
   ```

   Schlägt die Prüfung fehl (Agent nicht sichtbar), stimmt API-Key oder
   Workspace nicht — die Bridge startet dann zwar, meldet aber
   `agent_reachable: false` im Healthcheck und nimmt keine Sessions an.

## Schritt 2: Bridge-Server starten

Voraussetzungen: Docker + Docker Compose.

```bash
cp .env.example .env
# .env bearbeiten: MISTRAL_API_KEY und MISTRAL_AGENT_ID eintragen.
# Produktiv: Werte aus dem Secret Manager injizieren (siehe unten), .env nicht committen.
docker compose up -d --build
docker compose ps                      # bridge muss "healthy" sein
curl http://localhost:8000/health      # {"status": "ok", ..., "agent_reachable": true}
```

Beim Start verifiziert die Bridge die Agent-Erreichbarkeit
(`client.audio.agents.get_async`, gleiche Logik wie `scripts/verify_voice_agent.py`).
Bei Fehler (falscher Key/Agent-ID) gibt es eine klare Log-Meldung
("Agent nicht im Workspace sichtbar — API-Key/Workspace prüfen"), der
Container läuft weiter, `/health` meldet `agent_reachable: false` und neue
Satelliten-Verbindungen werden mit `error` + `end: agent_unreachable`
abgelehnt.

Logs (inkl. Latenz-Metriken):

```bash
docker compose logs -f bridge
# metric wake_to_first_audio_ms=...      (Wake Word → erster Audio-Chunk am Satellit)
# metric turn_end_to_first_audio_ms=...  (Agent-Status "thinking" → erster Audio-Chunk)
# metric session_end reason=... duration_ms=... wake_to_first_audio_ms=...
```

### Secret-Manager-Injektion (Produktiv)

Der Container konfiguriert sich ausschließlich über Environment-Variablen
(12-Factor). `.env` ist nur für lokales Testen gedacht und git-ignored.
Produktiv injizierst du die Werte aus deinem Secret Manager, z. B.:

- **Docker Secrets / Swarm**: `secrets:` in der Compose-Datei, Werte als `_FILE`-Varianten
- **Vault / SOPS / Cloud Secret Store**: Werte beim `docker compose up` in die
  Environment übergeben (z. B. via `docker compose --env-file <(sops -d .env.sops)`
  oder einer CI/CD-Pipeline)
- **HA OS / eigene Orchestrierung**: Env-Vars direkt am Container-Setzen

Niemals echte Werte in `.env.example` oder ins Repo committen.

## Schritt 3: Firmware bauen und flashen

Die Firmware wird ausschließlich im **HA ESPHome Device Builder** kompiliert;
es ist kein lokaler ESPHome-CLI-Build erforderlich. Die Packages und die
externe `va_bridge`-Komponente lädt der Builder zur Compile-Zeit von GitHub.

1. **Quellstand veröffentlichen**: Committe und pushe den gewünschten Stand
   direkt auf `main`. Trage in `firmware/xvf3800-bridge.yaml` bei
   `voice_assistant_repo` die URL deines Repositories ein und verwende
   `voice_assistant_ref: main`. Die Quelle für `va_bridge` bleibt ausdrücklich
   `path: firmware/components`.
2. **Device anlegen**: Im HA ESPHome Device Builder ein neues Device anlegen
   und den kompletten Inhalt von `firmware/xvf3800-bridge.yaml` einfügen.
   Voraussetzung ist **ESPHome 2026.12 oder neuer**.
3. **Secrets lokal anlegen**: `firmware/secrets.yaml.example` als Vorlage für
   `secrets.yaml` neben der Device-YAML im Builder verwenden. Die Datei ist
   durch `.gitignore` ausgeschlossen und darf niemals committed werden.

   ```bash
   # Native API: 32 Zufallsbytes, base64-kodiert
   openssl rand -base64 32

   # Sendspin: genau acht Dezimalziffern, in secrets.yaml unbedingt quoten
   python3 -c 'import secrets; print(f"{secrets.randbelow(90000000) + 10000000:08d}")'
   ```

   Eintragen sind `wifi_ssid`, `wifi_password`, `ota_password`,
   `bridge_token` (leer, wenn die Bridge keinen Token verlangt), `api_key`
   und `sendspin_pairing_code`. `api_key` ist nur der ESPHome-API-Schlüssel
   und nicht mit `MISTRAL_API_KEY` zu verwechseln. Die Sendspin-Konfiguration
   hat `unpaired_access: false`; der Code wird für die Kopplung eines
   Sendspin-Servers benötigt. Es ist keine Sendspin-Mikrofonquelle konfiguriert.
4. **Substitutions anpassen**:

   | Substitution | Bedeutung | Default |
   |---|---|---|
   | `voice_assistant_repo` / `voice_assistant_ref` | Git-Quelle der lokalen Packages und Komponente | siehe Datei |
   | `respeaker_lite_ref` | Einheitliche ReSpeaker-Referenz für Core, Hardware, LEDs, Komponenten und DSP-Firmware | `2026.12.6` |
   | `bridge_url` | WebSocket-Endpunkt der Bridge | `ws://192.168.1.10:8000/api/ws` |
   | `bridge_token` | Shared Token wie `SATELLITE_AUTH_TOKEN`; Übertragung als `Authorization: Bearer …` | leer |
   | `api_port` | Native ESPHome-API, separat von der Bridge | `6053` |
   | `wake_word_model` / `wake_word_id` | Start-Wake-Word-Modell und zugehörige ID | Okay Nabu / `okay_nabu` |
   | `stop_wake_word_model` / `stop_wake_word_probability_cutoff` | Internes Stop-Modell nur bei Pending/aktiver Session; konservativer Cutoff | Stop / `0.95` |
   | `mic_gain_factor` | Mikrofon-Gain (Wake-Word-Kanal) | `1` |
   | `tts_sample_rate` | Feste Downlink-Rate; muss exakt `SATELLITE_DOWNLINK_SAMPLE_RATE` entsprechen | `24000` |
   | `barge_in` | Full-Duplex-Barge-in; `false` sperrt den Uplink während Antworten | `false` |
   | `follow_up_timeout_ms` | Follow-up-Fenster pro Session | `8000` |
   | `led_*` / `mic_mute_leds` | LED-Farben, Standardhelligkeit, Mute-Positionen | siehe Datei |
   | `name` / `friendly_name` | Gerätename | `xvf3800-voice` |

   Die Wake-Word-Sensitivität ist nach dem Flash als HA-Select editierbar.
   Die übernommenen Cutoff-Werte (`217`, `176`, `143`) stammen aus dem
   Okay-Nabu-Original; bei einem anderen Modell müssen sie modellabhängig
   geprüft werden. Sie verändern nur das Startmodell, nicht den separaten
   Stop-Cutoff.

   Im Idle ist ausschließlich das konfigurierte Startmodell aktiv. Sobald
   `va_bridge.start` eine Session pending oder aktiv macht, wird es deaktiviert
   und ausschließlich das interne Stop-Modell aktiviert. Ein erneutes „Okay
   Nabu“ unterbricht die Session daher nicht. „Stop“ ruft bei Pending/aktiver
   Session `va_bridge.stop` auf, sendet bei bestehender Verbindung `bye` und
   schließt den WebSocket; nach dem Session-Ende wird wieder das Startmodell
   aktiviert. Das aktuelle
   Stop-Manifest liefert den Trigger-Namen `Stop`; der Handler akzeptiert
   außerdem `stop`. Der Cutoff `0.95` ist ein konservativer Startwert und muss
   am Device kalibriert werden. Ein fremdes „Stop“ oder ein Echo des Agenten
   kann weiterhin eine Erkennung auslösen; absolute Sprecher- oder Geräusch-
   trennung ist mit einem einzelnen Wake-Word-Modell nicht möglich. Der
   Barge-in-Schutz gilt während `speaking`; in `listening`/`thinking` bleibt
   der Mikrofon-Uplink offen, damit Kommandos funktionieren. Mistral-STT und
   Turn-Detection können Fremdstimmen in diesen Phasen weiterhin als Eingabe
   interpretieren.
5. **Kompilieren und Erstflash**: Im Builder zuerst „Validate“ und danach
   „Install“/„Compile“ ausführen. Für die Erstinstallation das XIAO ESP32-S3
   per USB mit dem Rechner verbinden und im Builder „Plug into this computer“
   verwenden; alternativ die erzeugte Binärdatei über ESPHome Web flashen.
   Erst danach „Install“ → „Wirelessly“ für OTA nutzen. Der Compile und der
   Hardwaretest sind bewusst **nicht** durch die statischen Repository-Prüfungen
   ersetzt.

Hardware-Hinweise (aus `packages/xvf3800/hardware.yaml` der einheitlichen
Referenz): Der XVF3800 ist I2S-Clock-Master, der ESP32 läuft als
I2S-Secondary (Slave) am Full-Duplex-Bus. Die DSP-Firmware `1.1.0` wird beim
Boot geprüft; Output Gain, DSP-Reflash und die aktualisierten DSP-/Codec-
Entitäten stammen aus demselben Package. Die Standard-ESPHome-Komponenten
bleiben dagegen direkt in `firmware/xvf3800-bridge.yaml` editierbar.

## Home Assistant: Device und Abnahme

1. Unter **Einstellungen → Geräte & Dienste → ESPHome** muss der Satellit online
   erscheinen. Falls die Discovery nicht automatisch erfolgt, die Integration
   manuell mit der Satelliten-IP und Port `6053` hinzufügen und denselben
   `api_key` aus `secrets.yaml` eingeben. Die native API ist verschlüsselt.
2. Erwartete sichtbare Entitäten sind insbesondere **Microphone Mute**,
   **Firmware Version**, **DSP Status**, **ASR output gain**, **AGC max gain
   (comms)**, **Output gain**, **DSP route**, **Voice Direction**, **Reflash
   DSP firmware**, **Mute sound**, **Wake sound**, **WiFi signal**, **Mistral
   Bridge connected**, **Mistral Bridge phase**, **Stop Mistral conversation**,
   **Beam lock**, **Wake word sensitivity**, **Media Player**, **Sendspin Group
   Media Player**, **LED Ring** und **LED Ring Color Preset**. Voice Direction
   und Reflash DSP firmware sind standardmäßig deaktiviert und können in HA
   aktiviert werden. Die Hardware-Entitäten stammen aus
   `packages/xvf3800/hardware.yaml`; die Bridge-Entitäten aus
   `firmware/packages/bridge.yaml`.
3. Es darf **kein** HA-Voice-Assistant-/Assist-Pipeline-Eintrag und keine
   `voice_assistant:`-Komponente am Satelliten geben. `voice_assistant_phase`
   beschreibt die Bridge-Conversation und die lokale LED-Anzeige;
   API-Connect/Disconnect überschreibt sie nicht. Wake Word und Mistral-Bridge
   funktionieren auch ohne HA-API.
4. „Okay Nabu“ sagen: Im ESPHome-Log müssen `starting session` und danach
   `websocket connected` erscheinen. Die Bridge öffnet erst jetzt die
   WebSocket-Verbindung; vor der Erkennung findet kein Audio-Streaming statt.
   Vor dem Wake Word und nach dem Gesprächsende ist deshalb `idle` bei
   getrennter WebSocket der Normalzustand. `not_ready` signalisiert fehlende
   WiFi-/Initialisierungsbereitschaft, `connecting` einen laufenden
   Verbindungsaufbau und `error` einen Bridge-/Verbindungsfehler. Ein zweites
   „Okay Nabu“ während der Session darf sie nicht beenden.
5. Eine Frage stellen: Die Mistral-Antwort muss hörbar sein. Im Firmware-Log
   müssen `session_start: tts_sample_rate=24000` und nach den ersten akzeptierten
   Audio-Bytes `playback started: 24000 Hz` erscheinen; die Bridge protokolliert
   zusätzlich `metric wake_to_first_audio_ms=...`. Die LED-Phasen
   Listening/Thinking/Speaking und anschließend Idle müssen zur Bridge passen.
   Umgebungsgeräusche und fremde Stimmen dürfen bei `barge_in: "false"` und
   `BARGE_IN=false` die laufende Antwort nicht über Barge-in abbrechen.
6. „Stop“ während des Pending-Verbindungsaufbaus und während einer aktiven
   Session sagen: Das Log muss `Stop wake word: stopping the running session`
   und `stopping session (local)` zeigen. Ein Pending-Reconnect wird abgebrochen;
   eine bereits aufgebaute Bridge-Session schließt mit `reason=satellite_bye`.
   Danach muss „Okay Nabu“ wieder eine neue Session starten. **Stop Mistral
   conversation** muss denselben lokalen Stop-Pfad auslösen.
7. Media und LEDs getrennt testen: Eine Announcement-/Media-Wiedergabe und
   Sendspin-Pairing (mDNS + TCP `8928`, Pairing-Code) funktionieren ohne
   Voice-Pipeline. Im Idle müssen LED Ring Ein/Aus, Farbe, Helligkeit, Effekte
   und Farbpresets den Ring verändern; Bridge-Phasen und Mute haben weiterhin
   Vorrang. Die Volume-Anzeige erscheint nach einer Lautstärkeänderung
   kurzzeitig. Das Trennen der ESPHome-Protokoll-/HA-API-Verbindung darf Wake
   Word, Bridge und LED-Zustand nicht verändern. Nach einem Reconnect zeigen
   die HA-Diagnoseentitäten den tatsächlichen Bridge-Status.
8. Timers/Alarm/Snooze sind absichtlich **nicht** in der Firmware enthalten:
   Die Original-Packages verlangen `voice_assistant`-Trigger, HA-Voice-Events
   und `timer_ringing`-Abhängigkeiten. Es wurden keine Platzhalter-Stubs
   eingebaut. Die empfohlene externe Umsetzung ist unter
   [Timer und Alarm](#timer-und-alarm) beschrieben.

## Projektvorgaben und Mistral Vibe

Die kanonische Projektvorgabe liegt versioniert in [`AGENTS.md`](AGENTS.md).
Vibe lädt sie für vertrauenswürdige Projektordner automatisch in den
Systemprompt. Für eine alternative Agent-Konfiguration ist
[`.vibe/agents/voice-assistant.toml`](.vibe/agents/voice-assistant.toml)
enthalten. Sie verweist auf `AGENTS.md` und behält ausdrücklich den
Standard-CLI-Prompt bei; Projektregeln werden nicht dupliziert:

```bash
vibe --agent voice-assistant
```

Den projektbezogenen Trust-Dialog für den Repository-Ordner bestätigen. Änderungen
an den Projektvorgaben gehören ausschließlich in `AGENTS.md`. Neue Änderungen
werden fokussiert direkt auf `main` committed und gepusht; es werden keine neuen
PRs erstellt. Die Vibe-Doku beschreibt
[Custom Agents](https://docs.mistral.ai/vibe/code/cli/agents) und die
[Konfiguration](https://docs.mistral.ai/vibe/code/cli/configuration).

## Timer und Alarm

Die Empfehlung steht ausführlich in
[`docs/timers-alarm-recommendation.md`](docs/timers-alarm-recommendation.md).
Kernpunkt: **nicht als alleiniges Skill im Voice Agent**. Der gespeicherte
Mistral Studio Agent soll eng begrenzte Tools beziehungsweise einen
serverseitigen Workspace-Connector verwenden. Die persistente Planung liegt in
nativen HA-Helfern (`timer`, `input_datetime`, `input_boolean`, `schedule`) und
Automationen mit nativen Triggern wie `timer.finished` und `time`.

Dadurch laufen Timer und Wecker ohne offene Voice-Session, ohne MCP in Bridge
oder Firmware und ohne HA-Voice-Pipeline. Ein lokaler Signalton verwendet den
vorhandenen Nicht-Voice-Media-Player; optional kommt eine mobile Benachrichtigung
dazu. Ein Skill kann später die Tool-Bedienung erklären, ersetzt aber weder
Tool noch Scheduler. Snooze und lokale Stop-Wörter sind erst nach einer
eigenständigen, vollständig Nicht-Voice-Alarmzustandsmaschine sinnvoll.

## Konfiguration: Env-Variablen

Alle Werte werden als Container-Env-Vars gesetzt; defaults stehen in
`.env.example`. Produktiv aus dem Secret Manager injizieren (siehe oben).
Modell-IDs (STT/TTS/LLM), Stimme, Instructions, Tools und Turn-Detection
werden **nicht** hier konfiguriert — sie stammen aus dem gespeicherten
Studio-Agenten.

| Variable | Pflicht | Default | Beschreibung |
|---|---|---|---|
| `MISTRAL_API_KEY` | ja | — | Mistral API Key (nie im Repo) |
| `MISTRAL_AGENT_ID` | ja | — | Agent-ID des Studio Voice Agent, niemals hard-coden |
| `MISTRAL_VOICE_ID` | nein | leer | Session-Override der Stimme (`tts.voice_id`); leer = Agent-Konfiguration |
| `MISTRAL_AGENT_VERSION` | nein | leer | Agent-Version pinnen; leer = neueste Version |
| `MISTRAL_SERVER_URL` | nein | `https://api.mistral.ai` | API-Basis-URL (Proxy/Tests) |
| `HOST` / `PORT` | nein | `0.0.0.0` / `8000` | Bind-Adresse im Container |
| `BRIDGE_PORT` | nein | `8000` | Publishter Host-Port (Compose) |
| `SATELLITE_SAMPLE_RATE` | nein | `16000` | Uplink-Rate (muss zur Firmware passen); Bridge resampelt nach 48 kHz |
| `SATELLITE_DOWNLINK_SAMPLE_RATE` | nein | `24000` | Downlink-Rate; `session_start` prüft sie gegen `tts_sample_rate` der Firmware; eine Abweichung bricht die Session mit klarer Log-Meldung ab |
| `SATELLITE_AUTH_TOKEN` | nein | leer | Shared Token; Satellit via `Authorization: Bearer …`; Legacy-`?token=` nur für die Migration und in Logs redigiert |
| `FOLLOW_UP_TIMEOUT_MS` | nein | `8000` | Follow-up-Fenster nach der finalen Antwort; aktive Tool-/MCP-Aufrufe pausieren den Timer (pro Session vom Satellit überschreibbar) |
| `MAX_SESSION_DURATION_MS` | nein | `120000` | Hartes Session-Budget |
| `BARGE_IN` | nein | `false` | `true` = `turn.allow_interruptions` des Agenten erben und Transkript-Barge-in erlauben; `false` = Unterbrechungen sperren und Antwort-Audio nicht durch Transkripte kürzen. Eine vorhandene `.env` mit `BARGE_IN=true` explizit auf `false` umstellen. |
| `LOG_LEVEL` | nein | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`; Query-/Bearer-Secrets werden redigiert, bekannte LiveKit-Stream-Infos und Healthcheck-Zugriffe gefiltert |
| `TURN_PORT` / `TURN_REALM` / `TURN_USER` / `TURN_PASSWORD` | nein | siehe `.env.example` | coturn (nur WebRTC-Roadmap, Profil `turn`) |

## Netzwerk / Firewall zwischen den Zonen

Der WebSocket-Transport zur Bridge und die native HA-API sind getrennte
Regeln. Die native API lauscht auf dem Satelliten; Home Assistant verbindet
sich normalerweise dorthin. Return Traffic ist bei stateful Firewalls jeweils
automatisch erlaubt.

| Regel | Richtung | Protokoll / Port | Zweck |
|---|---|---|---|
| **Bridge** | Satellit → Docker-Host | TCP `8000` (oder `BRIDGE_PORT`) | WebSocket `/api/ws`, PCM16-Audio bidirektional; kein UDP/TURN |
| **HA-API** | HA ↔ Satellit (meist HA → Satellit) | TCP `6053` (oder `api_port`) | Verschlüsselte native ESPHome-API für Device, Sensoren, Parameter, Diagnose, Media und LEDs; keine Voice-Pipeline |
| **Build** | Builder → GitHub/ESPHome-Quellen | TCP `443` | Packages, externe Komponenten, Modelle und Sounds beim Kompilieren laden |
| **OTA** | Admin/Builder → Satellit | TCP `3232` (ESPHome-OTA-Default) | Drahtloses Flashen nach der Erstinstallation per USB |
| **Sendspin (optional)** | Satellit ↔ Sendspin-Server | TCP `8928`; mDNS UDP `5353` | Nicht-Voice-Media und Pairing; keine Mikrofonquelle konfiguriert |
| **Mistral** | Bridge → Internet | TCP `443` plus LiveKit-UDP/TCP | Mistral-API und Voice-Agents-Media |
| **Admin** | Admin → Bridge | TCP `8000` | `/health` und Bridge-Administration |

Für die Voice-Strecke zwischen Satellit und Bridge ist nur **TCP `8000`**
freizugeben. **TCP `6053` ist eine separate HA-Regel** und darf nicht mit dem
Bridge-Port vermischt werden. Build-, OTA-, HA-API- und Sendspin-Regeln sind
ebenfalls getrennt zu pflegen. mDNS/DNS-Discovery für HA und Sendspin ist
optional, sofern IP-Adressen statisch eingetragen werden.

**TURN-Fallback (Roadmap)**: Der aktuelle Transport ist WebSocket; aiortc und
TURN sind nicht aktiv. Erst eine später beauftragte WebRTC-Umstellung würde
zusätzliche UDP-/TURN-Regeln erfordern. coturn ist deshalb nicht Teil der
aktuellen Satellitenstrecke.

**Reverse-Proxy/TLS (Option)**: Ein kommentiertes Caddy-Beispiel liegt in der
`docker-compose.yaml`. Hinter TLS-Proxy nutzt der Satellit `wss://...`.

## Testen

**Agent-Erreichbarkeit (manueller Smoke-Test)** — dasselbe Script, das die
Bridge beim Start ausführt:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install "mistralai[voice-agents]"
python3 -m pip show mistralai          # bestätigt die Installation im venv
MISTRAL_API_KEY=... MISTRAL_AGENT_ID=... python3 scripts/verify_voice_agent.py
# -> "OK: Agent sichtbar -> <id> | <name>" (Exit 0) oder Liste sichtbarer Agenten (Exit 1)
```

Hinweis: Das Script selbst braucht nur das Basis-Paket (`python3 -m pip
install mistralai`). Das Extra `voice-agents` zieht `pyaudio` nach (PortAudio-
Systembibliothek) — auf Headless-Systemen ohne PortAudio stattdessen
`python3 -m pip install mistralai livekit numpy` verwenden; die Bridge selbst
kommt ohne pyaudio aus, da sie ein Custom Audio Interface statt Mikrofon/
Lautsprecher nutzt.

**Bridge allein** (ohne Satellit):

```bash
cd server
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q                    # Pipeline-Tests (Fakes)
.venv/bin/python -u tests/smoke_inprocess.py     # Health, Auth, WS-Guard, Fehlerpfade
```

**Firmware-Host-Tests** (mit `g++`, ohne ESPHome-Compile):

```bash
python3 firmware/tests/host/run.py --sanitize
```

Sie kompilieren die echte `va_bridge.cpp` gegen Host-Stubs und prüfen unter
anderem Speaker-Restart, verlustfreies Audio-Requeue, die Sample-Rate-Prüfung,
aufgeschobenen WebSocket-Cleanup, den Reconnect nach einem anfänglichen
Verbindungsfehler, das Ignorieren veralteter Client-Events und die
Authorization-Header-Authentifizierung ohne Token in der URL.
`--sanitize` aktiviert AddressSanitizer und UndefinedBehaviorSanitizer.

**Firmware statisch prüfen**: YAML-Syntax, Package-Reihenfolge, eindeutige IDs,
vorhandene referenzierte Hardware-IDs und das Fehlen verbotener
Voice-/Timer-Aktionen werden gesondert geprüft. Das ist kein Firmware-Compile.
Im HA Builder anschließend „Validate“ und „Install“ ausführen; der Compile und
der Hardwaretest bleiben offene Abnahmeschritte.

**End-to-End am Device**:

1. „Okay Nabu“ sagen → LED wechselt auf „listening“ (blau), Wake-Sound
   (optional). Ein zweites „Okay Nabu“ während der Session wird ignoriert.
2. Frage stellen → erste Antwort-Audio (Ziel `< 2 s` ab Turn-Ende); messbar im
   Bridge-Log: `metric turn_end_to_first_audio_ms=...` und
   `metric wake_to_first_audio_ms=...`.
3. **Stop und Geräuschschutz**: „Stop“ bricht Pending und aktive Sessions über
   `va_bridge.stop` ab. Bei `barge_in: "false"` und `BARGE_IN=false` werden
   während `speaking` keine Mikrofon-Chunks an die Bridge gesendet; Transkripte
   lösen weder `barge_in` noch das Verwerfen von Antwort-Chunks aus. Zum
   Vergleich kann Barge-in auf beiden Seiten ausdrücklich aktiviert werden:
   Dann stoppt ein User-Transkript die Antwort serverseitig, die Bridge sendet
   `barge_in` und verwirft restliche Chunks bis zur nächsten Sprechphase.
4. **Gesprächsende**: Nach der finalen Antwort und `follow_up_timeout_ms`
   ohne neue Sprache oder aktive Tool-Calls erscheint
   `metric session_end reason=follow_up_timeout ...`; WebSocket und
   Voice-Agents-Session sind geschlossen (Session in der Studio-Session-
   Übersicht beendet, `active_sessions` im `/health` zurück auf 0).
5. **Tools/MCP**: Bei einer Antwort mit angekündigten Schritten müssen
   `tool ... started` und später `tool ... ended` im Bridge-Log erscheinen.
   Während aktiver Aufrufe darf kein `follow_up_timeout` ausgelöst werden.
   Erst nach dem letzten Tool-Ergebnis und der finalen Agent-Antwort startet
   das Follow-up-Fenster erneut; `MAX_SESSION_DURATION_MS` bleibt als hartes
   Limit wirksam.
6. **Fehlerfall**: Falsche Agent-ID/API-Key → klare Log-Meldung beim Start,
   `/health` zeigt `agent_reachable: false`, Satellit bekommt `error` +
   `end: agent_unreachable` — kein Container-Crash.
7. **Stability**: Ist die Bridge beim Wake Word nicht erreichbar, muss der
   Satellit `websocket disconnected` und `reconnecting in ... ms` protokollieren,
   den pending Verbindungsaufbau mit Exponential-Backoff wiederholen und dabei
   nicht abstürzen. Die Bridge Phase zeigt währenddessen `connecting`; nach
   fünf erfolglosen Wiederholungen erscheint der Fehlerzustand. Auch eine
   aufgebaute Session wird nach Verbindungsverlust mit Backoff neu gestartet;
   lokaler Stop und bridge-seitiges `end` lösen dagegen
   keinen Reconnect aus. WiFi aus → LED Fehlerzustand (rot blinkend); WiFi an →
   automatischer Reconnect ohne Crash.

## Satellit↔Bridge-Protokoll

Eine WebSocket-Verbindung pro Gespräch (pro Wake-Word-Event), Endpunkt
`/api/ws`. Die Authentifizierung erfolgt über
`Authorization: Bearer <bridge_token>`; Legacy-`?token=` wird während der
Migration akzeptiert und in Logs redigiert. Das Audioprotokoll bleibt
unverändert; die Firmware-Packages wurden lediglich um die native HA-API und
nicht-Voice-Entitäten ergänzt.

| Richtung | Typ | Inhalt |
|---|---|---|
| Satellit → Bridge | binary | PCM16LE mono, 16 kHz; bei `barge_in=false` während `speaking` gesperrt und Puffer geleert |
| Satellit → Bridge | text | `{"type":"hello","follow_up_timeout_ms":N}` einmal pro Session; `{"type":"bye"}` bei lokalem Stop |
| Bridge → Satellit | binary | Agenten-Audio PCM16LE mono, Rate aus `session_start` (Streaming Playback: sofort abspielen); nur während der Sprech-Phasen |
| Bridge → Satellit | text | `session_start`, `phase` (listening/thinking/speaking/idle/error), `barge_in`, `end` (reason), `error` |

Session-Lifecycle: Start-Wake-Word im Idle → Satellit öffnet WS und schaltet
auf das Stop-Modell → Bridge startet eine **Voice-Agents-Session**
(`client.audio.sessions.init(agent_id=..., audio_interface=...)` mit Custom
Audio Interface) → Audio fließt (Satellit-PCM wird auf das 48-kHz-SDK-Format
resampelt, Agenten-Audio zurück auf die Downlink-Rate) →
`agent_state_changed`-Events treiben die LED-Phasen
(listening/thinking/speaking) → Agenten-Audio wird nur während "speaking"
weitergereicht. `tool_call_started`/`tool_call_ended` pausieren den
Follow-up-Timer während aktiver Tool-/MCP-Aufrufe; er startet erst bei
`listening`/`idle` ohne aktive Tools erneut. Nur bei aktiviertem Barge-in führt
ein User-Transkript während "speaking" zu `barge_in` und verworfenen Chunks;
die Unterbrechung selbst
übernimmt dann die Turn-Konfiguration (`turn.allow_interruptions`). Bei
`BARGE_IN=false` setzt die Bridge diese Option explizit auf `false` und der
Transcript-Handler löst keinen Playback-Abbruch aus. „Stop“ oder der HA-Button
enden über `bye`; Follow-up-Timeout, Max-Dauer, Disconnect, agent-seitiges
Session-Ende oder ein fataler Fehler verwenden denselben Cleanup. `close()`
beendet die Session serverseitig und alle Tasks (keine Zombie-Sessions).

## Roadmap: WebRTC-Transport

Entschieden wurde: **erst WebSocket, WebRTC später**. Der WebRTC-Ausbau
(aiortc auf der Bridge, `POST /api/offer`-SDP-Exchange, Opus) ist vorbereitet
durch:

- die klar getrennte Transportschicht: `session.py` orchestriert die Session,
  das Satelliten-Protokoll ist in `protocol.py` kapselt; ein WebRTC-Transport
  (`server/app/webrtc.py` mit aiortc) kann die WebSocket-Schicht ersetzen,
  ohne die Voice-Agents-Anbindung anzufassen (das Custom Audio Interface
  bleibt gleich, nur die PCM-Quelle/Senke ändert sich).
- coturn ist als optionales Compose-Profil (`turn`) vorbereitet.

**Hintergrund, warum WebRTC nicht von Anfang an**: Die vorhandene Firmware
verwendet `va_bridge` mit raw PCM über WebSocket. Ein WebRTC-Transport wäre
eine eigene C++-ESPHome-External-Component (SDP-Signaling, ICE, DTLS-SRTP und
Opus) und müsste hardwareseitig getestet werden. Er ist weder im Server noch
in der Firmware aktiv; die Server-Seite könnte unabhängig davon später
erweitert werden.

## Bewusste Abweichungen und Grenzen

- **Transport ist WebSocket (PCM16), nicht WebRTC** — siehe Roadmap. Im Heimnetz
  latenztechnisch vertretbar; TCP Head-of-Line-Blocking bei Paketverlust ist
  der Preis.
- **HA-API nur für Nicht-Voice**: Wake Word und Mistral-Bridge benötigen keine
  HA-API. WiFi- und Bridge-Zustand steuern Bereitschaft und LEDs;
  API-Client-Events verändern die Conversation-Phase nicht.
- **SDK-Audioformat ist 48 kHz** (Voice-Agents-Session, beidseitig): Die
  Bridge resampelt 16 kHz → 48 kHz (Uplink) und 48 kHz → 24 kHz (Downlink)
  mit linearer Interpolation. Der Satellit empfängt die konfigurierte
  Downlink-Rate und resampelt sie für die Mixer-Kette auf 48 kHz.
- **Downlink nur während "speaking"**: Der SDK-Mixer emitiert kontinuierlich
  20-ms-Blöcke (inkl. Rauschboden); die Bridge reicht nur Blöcke während der
  Sprech-Phase weiter und verwirft nach Barge-in — sonst würde Dauer-Stille
  gestreamt.
- **Einheitliche ReSpeaker-Referenz**: Core, Hardware, Komponenten, DSP-Firmware
  und LED-Engine stammen aus `formatBCE/Respeaker-ESPHome-integration` Release
  `2026.12.6`. Nicht importiert werden die Complete-Packages für XVF3800-Basis,
  Voice Assistant, Media Player und Timers/Alarm. Die Standard-ESPHome-
  Komponenten bleiben in der Geräte-YAML editierbar.
- **Bridge-Hardware**: `bridge-hardware.yaml` ergänzt den vom Referenz-
  Hardware-Package nicht mehr enthaltenen Mixer-Eingang
  `va_bridge_mixing_input` und den Resampler `va_bridge_resampling_speaker`.
- **LED-Adaption**: Die neue LED-Engine wird direkt geladen. `leds-remove.yaml`
  entfernt Timer-Skripte und die ursprünglichen Dispatcher; `leds-bridge.yaml`
  legt danach die voice- und timerfreien Varianten an. Es existiert genau ein
  `control_leds`; LED Ring, Effekte und Farbpresets kommen aus der Referenz.
- **Timers/Alarm/Snooze ausgelassen**: Die Originalimplementierung hängt an
  HA-Voice-Triggern, Voice-Events und `timer_ringing`. Sie wurde nicht
  unvollständig umgebaut und nicht durch Stubs ersetzt. Die externe
  Architekturempfehlung ist unter [Timer und Alarm](#timer-und-alarm) verlinkt.
- **STT-Spracherkennung**: Steht im Agenten auf Auto-Detect, kann bei
  synthetischer Test-Sprache die Sprache falsch raten (im E2E-Test Deutsch →
  Russisch/Englisch transkribiert). Für Deutsch im Studio-Agenten
  `stt.language: "de"` setzen.
- **Getestet auf `main`**: 24 Server-Pytest-Tests, der In-Process-Smoke-Test
  und die Firmware-Host-Tests mit ASan/UBSan bestehen. ESPHome 2026.12.3
  validiert die Konfiguration und erzeugt mit `compile --only-generate` den
  C++-Quelltext (jeweils ohne Firmware-Compile). Die Konfiguration enthält
  keine Timer-IDs, keine `voice_assistant:`-Komponente und genau einen
  LED-Dispatcher. Zuvor wurde
  die Bridge außerdem gegen einen echten Studio-Agenten getestet
  (Session-Init, Connect, Sprach-Uplink → Transkript → Agenten-Antwort
  als Downlink-Audio, Phasen-Folge listening/thinking/speaking/listening und
  sauberes Session-Ende). **Nicht getestet**: Firmware-Compile im HA Builder,
  OTA-/USB-Flash, HA-Entity-Darstellung, Sendspin-Pairing und Audio/LEDs auf
  echter Hardware sowie Barge-in mit echten Sprechern. Diese Schritte bitte
  anhand der obigen Abnahmeliste auf deiner Seite verifizieren.

## Projektstruktur

```
├── AGENTS.md                    # Kanonische Projektvorgabe für Coding Agents
├── .vibe/agents/
│   └── voice-assistant.toml     # Alternativer Vibe-Agent mit Verweis auf AGENTS.md
├── docs/
│   └── timers-alarm-recommendation.md
├── docker-compose.yaml          # Bridge (+ optional coturn, Profil "turn")
├── .env.example                 # Env-Referenz (Doku, keine echten Werte)
├── scripts/
│   └── verify_voice_agent.py    # Manueller Smoke-Test: Agent-Erreichbarkeit
├── server/
│   ├── Dockerfile, requirements.txt, requirements-dev.txt, pytest.ini
│   ├── app/
│   │   ├── main.py              # FastAPI: /health (agent_reachable), /api/ws,
│   │   │                        # Start-Verifikation, Session-Registry
│   │   ├── config.py            # 12-Factor Env-Config (pydantic-settings)
│   │   ├── protocol.py          # Satellit↔Bridge-Protokoll
│   │   ├── voice_agent.py       # Custom Audio Interface + PCM-Resampler
│   │   └── session.py           # Voice-Agents-Session: Events, Phasen, Barge-in
│   └── tests/                   # pytest (Fakes) + In-Process-Smoke-Test
└── firmware/
    ├── xvf3800-bridge.yaml      # Geräte-YAML und editierbare Standardkomponenten
    ├── secrets.yaml.example
    ├── packages/
    │   ├── bridge-base.yaml     # externe Komponenten, WiFi/API-Events, Media
    │   ├── bridge-hardware.yaml # Bridge-Mixer-Eingang und Resampler
    │   ├── leds-remove.yaml     # Timer-/Original-LED-Dispatcher entfernen
    │   ├── leds-bridge.yaml     # voice-/timerfreie LED-Dispatcher
    │   ├── bridge.yaml          # va_bridge, Diagnose, Sensitivität, Beam Lock
    │   └── bridge-wake.yaml     # Wake-Word-Handler (nach bridge.yaml!)
    └── components/va_bridge/    # C++-External-Component (WebSocket-Link)
```

Doku-Quellen: [Voice Agents](https://docs.mistral.ai/studio/audio/voice-agents),
[Sessions](https://docs.mistral.ai/studio/audio/voice-agents/sessions),
[Custom Audio Interfaces](https://docs.mistral.ai/studio/audio/voice-agents/custom-audio),
[Agent-Konfiguration](https://docs.mistral.ai/studio/audio/voice-agents/configuration),
[ESPHome native API](https://esphome.io/components/api/),
[microWakeWord](https://esphome.io/components/micro_wake_word/),
[Sendspin](https://esphome.io/components/sendspin/) und
[Speaker Source Media Player](https://esphome.io/components/media_player/speaker_source/).

Firmware-Referenz (Release `2026.12.6`):
[formatBCE/Respeaker-ESPHome-integration](https://github.com/formatBCE/Respeaker-ESPHome-integration).
Direkt geladen werden `packages/core/base.yaml`,
`packages/xvf3800/hardware.yaml` und `packages/xvf3800/leds.yaml`.
Übernommen wurden nur die oben beschriebenen Nicht-Voice-Anteile; Complete-
Packages mit HA-Voice- oder Timer-Abhängigkeiten werden nicht importiert.
