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
   Assistant. **Keine Laufzeit-Kommunikation mit Home Assistant** (kein `api:`,
   keine HA-Aktionen, keine HA-Events).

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
- [Konfiguration: Env-Variablen](#konfiguration-env-variablen)
- [Netzwerk / Firewall zwischen den Zonen](#netzwerk--firewall-zwischen-den-zonen)
- [Testen](#testen)
- [Satellit↔Bridge-Protokoll](#satellitbridge-protokoll)
- [Roadmap: WebRTC-Transport](#roadmap-webrtc-transport)
- [Bewusste Abweichungen und Grenzen](#bewusste-abweichungen-und-grenzen)

## Schnellstart

```bash
# 1. Repo klonen, Secrets setzen (nie committen!)
cp .env.example .env        # MISTRAL_API_KEY + MISTRAL_AGENT_ID eintragen

# 2. Bridge starten
docker compose up -d
curl http://localhost:8000/health
# -> {"status": "ok", ..., "agent_reachable": true}

# 3. Firmware: firmware/xvf3800-bridge.yaml im HA ESPHome Device Builder
#    anlegen (Details unten), substitutions anpassen, kompilieren, OTA flashen.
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
jeweilige Session und verändern den gespeicherten Agenten nicht.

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

Die Firmware wird ausschließlich über den **ESPHome Device Builder in Home
Assistant** gebaut (kein `esphome`-CLI-Workflow nötig).

1. **Repo pushen**: Pushe dieses Repository nach GitHub. Trage in
   `firmware/xvf3800-bridge.yaml` bei `voice_assistant_repo` die URL deines
   Forks ein (die Packages und die `va_bridge`-Komponente werden zur
   Compile-Zeit von dort geladen).
2. **Device anlegen**: Im HA ESPHome Device Builder ein neues Device anlegen
   und den Inhalt von `firmware/xvf3800-bridge.yaml` einfügen.
3. **Secrets**: `firmware/secrets.yaml.example` als Vorlage für `secrets.yaml`
   neben der Device-YAML verwenden (WiFi, OTA-Passwort, optional Bridge-Token).
4. **Substitutions anpassen** (alles Praxisrelevante steht am Dateianfang):

   | Substitution | Bedeutung | Default |
   |---|---|---|
   | `bridge_url` | WebSocket-Endpunkt der Bridge | `ws://192.168.1.10:8000/api/ws` |
   | `bridge_token` | Shared Token (wie `SATELLITE_AUTH_TOKEN`) | leer |
   | `wake_word_model` / `wake_word_id` | Wake-Word-Modell (Austausch ohne Package-Änderung) | Okay Nabu |
   | `mic_gain_factor` | Mikrofon-Gain (Wake-Word-Kanal) | `1` |
   | `tts_sample_rate` | Downlink-Rate (wie `SATELLITE_DOWNLINK_SAMPLE_RATE`) | `24000` |
   | `barge_in` | Full-Duplex-Barge-in (AEC erforderlich) | `true` |
   | `follow_up_timeout_ms` | Follow-up-Fenster pro Session | `8000` |
   | `led_*` / `mic_mute_leds` | LED-Farben, Helligkeit, Mute-Positionen | siehe Datei |
   | `name` / `friendly_name` | Gerätename | `xvf3800-voice` |

5. **Kompilieren & OTA**: Im Builder „Install“ → „Wirelessly“ (OTA). Beim ersten
   Flash per USB, danach OTA. Voraussetzung: **ESPHome 2026.12+** (das Core-
   Package setzt `min_version: 2026.12.0`).

Hardware-Hinweise (aus dem Basis-Repo übernommen): Der XVF3800 ist I2S-Clock-
Master, der ESP32 läuft als I2S-Secondary (Slave); die XVF3800-Firmware-Version
wird beim Boot gelesen und ESPHome wartet darauf (on_boot-Logik in
`hardware.yaml`).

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
| `SATELLITE_DOWNLINK_SAMPLE_RATE` | nein | `24000` | Downlink-Rate; wird dem Satelliten in `session_start` angesagt |
| `SATELLITE_AUTH_TOKEN` | nein | leer | Shared Token; Satellit via `?token=` |
| `FOLLOW_UP_TIMEOUT_MS` | nein | `8000` | Follow-up-Fenster (pro Session vom Satellit überschreibbar) |
| `MAX_SESSION_DURATION_MS` | nein | `120000` | Hartes Session-Budget |
| `BARGE_IN` | nein | `true` | `true` = `turn.allow_interruptions` des Agenten erben; `false` = pro Session abschalten |
| `LOG_LEVEL` | nein | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` — Groß-/Kleinschreibung egal |
| `TURN_PORT` / `TURN_REALM` / `TURN_USER` / `TURN_PASSWORD` | nein | siehe `.env.example` | coturn (nur WebRTC-Roadmap, Profil `turn`) |

## Netzwerk / Firewall zwischen den Zonen

Aktuell (WebSocket-Transport zum Satelliten):

| Richtung | Protokoll | Port | Zweck |
|---|---|---|---|
| Satellit → Bridge | TCP | `8000` (oder `BRIDGE_PORT`) | WebSocket `/api/ws` (Signaling + Audio, bidirektional) |
| Bridge → Internet | TCP 443 + UDP | `api.mistral.ai` / LiveKit | Mistral-API (HTTPS) + Voice-Agents-Media (LiveKit/WebRTC, UDP/TCP 443) |
| Admin → Bridge | TCP | `8000` | `/health`, Logs |

Regeln zwischen den Zonen: **Satelliten-Zone → Bridge-Zone, TCP 8000**
erlauben (established/return traffic automatisch). Kein UDP nötig zwischen
den Zonen. Die Bridge selbst braucht ausgehenden Zugriff auf die Mistral-
API und die LiveKit-Media-Infrastruktur (UDP; fällt auf TCP/TLS zurück).

**TURN-Fallback (Roadmap)**: Sobald der Satellit WebRTC spricht (siehe Roadmap),
wird der Media-Path zwischen den Zonen UDP. Dann zusätzlich freigegeben:

| Richtung | Protokoll | Port | Zweck |
|---|---|---|---|
| Satellit ↔ Bridge | UDP | `50000–50100` (aiortc-Port-Range, konfigurierbar) | WebRTC-Media direkt |
| Satellit ↔ coturn | UDP/TCP | `3478` (+ Relay-Range `49160–49200/udp`) | TURN-Fallback, wenn direktes UDP blockiert ist |

coturn aktivieren: `docker compose --profile turn up -d` (Credentials via
`TURN_*`-Env-Vars aus dem Secret Manager).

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
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q                    # Pipeline-Tests (Fakes)
.venv/bin/python -u tests/smoke_inprocess.py     # Health, Auth, WS-Guard, Fehlerpfade
```

**End-to-End am Device**:

1. Wake Word sagen → LED wechselt auf „listening“ (blau), Wake-Sound (optional).
2. Frage stellen → erste Antwort-Audio (Ziel `< 2 s` ab Turn-Ende); messbar im
   Bridge-Log: `metric turn_end_to_first_audio_ms=...` und
   `metric wake_to_first_audio_ms=...`.
3. **Barge-in**: Während die Antwort läuft, weiter sprechen → die Session
   (Turn-Konfiguration des Agenten) stoppt die Antwort serverseitig; die
   Bridge sendet `barge_in` (Satellit leert die Puffer) und verwirft die
   restlichen Audio-Chunks, bis der Agent wieder spricht.
4. **Gesprächsende**: Nach `follow_up_timeout_ms` ohne neue Sprache
   Closing-Log `metric session_end reason=follow_up_timeout ...`; WebSocket
   und Voice-Agents-Session sind geschlossen (Session in der Studio-Session-
   Übersicht beendet, `active_sessions` im `/health` zurück auf 0).
5. **Fehlerfall**: Falsche Agent-ID/API-Key → klare Log-Meldung beim Start,
   `/health` zeigt `agent_reachable: false`, Satellit bekommt `error` +
   `end: agent_unreachable` — kein Container-Crash.
6. **Stability**: WiFi aus → LED Fehlerzustand (rot blinkend); WiFi an →
   automatischer Reconnect mit Exponential-Backoff; kein Crash bei
   abgebrochener Verbindung. Erneuter Verbindungsaufbau erst beim nächsten
   Wake-Word-Event.

## Satellit↔Bridge-Protokoll

Eine WebSocket-Verbindung pro Gespräch (pro Wake-Word-Event), Endpunkt
`/api/ws` (optional `?token=...`). Das Protokoll ist unverändert zur
Vorversion — die Firmware muss nicht angepasst werden.

| Richtung | Typ | Inhalt |
|---|---|---|
| Satellit → Bridge | binary | PCM16LE mono, 16 kHz (Mikrofon-Uplink, kontinuierlich während der Session) |
| Satellit → Bridge | text | `{"type":"hello","follow_up_timeout_ms":N}` einmal pro Session; `{"type":"bye"}` bei lokalem Stop |
| Bridge → Satellit | binary | Agenten-Audio PCM16LE mono, Rate aus `session_start` (Streaming Playback: sofort abspielen); nur während der Sprech-Phasen |
| Bridge → Satellit | text | `session_start`, `phase` (listening/thinking/speaking/idle/error), `barge_in`, `end` (reason), `error` |

Session-Lifecycle: Wake Word → Satellit öffnet WS → Bridge startet eine
**Voice-Agents-Session** (`client.audio.sessions.init(agent_id=...,
audio_interface=...)` mit Custom Audio Interface) → Audio fließt
(Satellit-PCM wird auf das 48-kHz-SDK-Format resampelt, Agenten-Audio
zurück auf die Downlink-Rate) → `agent_state_changed`-Events treiben die
LED-Phasen (listening/thinking/speaking) → Agenten-Audio wird nur während
"speaking" weitergereicht. Barge-in: User-Transkript während "speaking" →
Bridge sendet `barge_in` und verwirft Chunks; die Unterbrechung selbst
übernimmt die Turn-Konfiguration der Session (`turn.allow_interruptions`).
Ende: Follow-up-Timeout, Max-Dauer, `bye`/Disconnect, agent-seitiges
Session-Ende oder fataler Fehler → `close()` in `finally` beendet die
Session serverseitig und alle Tasks (keine Zombie-Sessions).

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

**Hintergrund, warum WebRTC nicht von Anfang an**: ESPHome hat keine
WebRTC-Komponente (offiziell oder im Basis-Repo — das Basis-Repo streamt selbst
raw PCM über WebSocket via `va_pipecat`). WebRTC auf dem ESP32 existiert nur als
ESP-IDF-SDKs (`pipecat-esp32`, `espressif/esp_peer`/`libpeer` mit mbedTLS/
SHA-256-Fingerprints), die nicht über den HA ESPHome Builder mit YAML-Packages
baubar sind. Der WebRTC-Ausbau erfordert eine eigene C++-ESPHome-External-
Component (SDP-Signaling via `POST /api/offer`, ICE, DTLS-SRTP, Opus) — ein
eigenständiges Embedded-Projekt, das hardwareseitig getestet werden muss.
Die Server-Seite (aiortc) kann unabhängig davon schon gebaut werden.

## Bewusste Abweichungen und Grenzen

- **Transport ist WebSocket (PCM16), nicht WebRTC** — siehe Roadmap. Im Heimnetz
  latenztechnisch vertretbar; TCP Head-of-Line-Blocking bei Paketverlust ist
  der Preis.
- **SDK-Audioformat ist 48 kHz** (Voice-Agents-Session, beidseitig): Die
  Bridge resampelt 16 kHz → 48 kHz (Uplink) und 48 kHz → 24 kHz (Downlink)
  mit linearer Interpolation. Die Satelliten-Seite bleibt unverändert.
- **Downlink nur während "speaking"**: Der SDK-Mixer emitiert kontinuierlich
  20-ms-Blöcke (inkl. Rauschboden); die Bridge reicht nur Blöcke während der
  Sprech-Phase weiter und verwirft nach Barge-in — sonst würde Dauer-Stille
  gestreamt.
- **Basis-Packages teilweise ersetzt statt nur `!remove`**: Die Core-Packages
  `voice-assistant.yaml`, `media-player.yaml`, `timers-alarm.yaml` und das
  `leds.yaml` des Basis-Repos sind tief mit Home Assistant verwoben
  (`homeassistant.event`-Actions, `api:`-Actions, Sendspin, Timer, Verweise auf
  `api_id`/`timer_ringing`/`external_media_player`). Eine Entfernung einzelner
  Skripte per `!remove` ist in ESPHome nicht möglich (nur ganze Keys), daher
  bindet die Device-YAML nur die HA-freien Bausteine ein (`hardware.yaml`,
  `core/base.yaml` mit `api: !remove`) und bringt eigenen, kompakten Ersatz
  mit (`bridge-base.yaml`, `leds-bridge.yaml`, `bridge.yaml`, `bridge-wake.yaml`).
  Die **Struktur** des Basis-Repos bleibt erhalten: Wake-Word-Handler in eigener
  Datei, die nach dem Haupt-Package eingebunden wird (`bridge-wake.yaml` nach
  `bridge.yaml` — die `pipecat.yaml`/`pipecat-wake.yaml`-Reihenfolgeregel).
- **Downlink Kette**: `pipecat_resampling_speaker` aus `hardware.yaml` wird
  wiederverwendet (Id-Behaltung, keine Hardware-Änderung).
- **STT-Spracherkennung**: Steht im Agenten auf Auto-Detect, kann bei
  synthetischer Test-Sprache die Sprache falsch raten (im E2E-Test Deutsch →
  Russisch/Englisch transkribiert). Für Deutsch im Studio-Agenten
  `stt.language: "de"` setzen.
- **Getestet**: Server-Pipeline (11 Tests + In-Process-Smoke-Test), echter
  End-to-End-Lauf der Bridge gegen den echten Studio-Agenten (Session-Init,
  Connect, Sprach-Uplink → Transkript → Agenten-Antwort als Downlink-Audio,
  Phasen-Folge listening/thinking/speaking/listening, `turn_end_to_first_
  audio_ms` ≈ 0,5 s, sauberes Session-Ende). **Nicht getestet**:
  `docker compose up` (kein Docker-Daemon in der Build-Umgebung), OTA-Flash
  und Audio auf echter Hardware, Barge-in mit echten Sprechern. Diese
  Schritte bitte auf deiner Seite verifizieren.

## Projektstruktur

```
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
    ├── xvf3800-bridge.yaml      # Geräte-YAML (die eine Datei im HA Builder)
    ├── secrets.yaml.example
    ├── packages/
    │   ├── bridge-base.yaml     # externe Komponenten, api:!remove, Sounds
    │   ├── leds-bridge.yaml     # LED-Zustandsmaschine (Substitutionen)
    │   ├── bridge.yaml          # va_bridge-Config + Wake-Word-Engine
    │   └── bridge-wake.yaml     # Wake-Word-Handler (nach bridge.yaml!)
    └── components/va_bridge/    # C++-External-Component (WebSocket-Link)
```

Doku-Quellen: [Voice Agents](https://docs.mistral.ai/studio/audio/voice-agents),
[Sessions](https://docs.mistral.ai/studio/audio/voice-agents/sessions),
[Custom Audio Interfaces](https://docs.mistral.ai/studio/audio/voice-agents/custom-audio),
[Agent-Konfiguration](https://docs.mistral.ai/studio/audio/voice-agents/configuration).
