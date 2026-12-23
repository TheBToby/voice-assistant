# Self-hosted Voice Assistant — Mistral Studio Agent + ESP32-S3 Satellit

Ein Echtzeit-Voice-Assistant aus zwei Komponenten:

1. **Bridge-Server** (Python/FastAPI, Docker): nimmt Audio vom Satelliten per
   WebSocket entgegen, reicht es durch die Mistral-Pipeline
   (Voxtral-Realtime-STT mit serverseitiger Turn-Detection → dein Agent über die
   Conversations-API → Voxtral-Realtime-TTS) und streamt die Audio-Antwort
   zurück. Kein Pipecat, keine eigene VAD-/Turn-/Bot-Logik.
2. **Satelliten-Firmware** (ESPHome): reSpeaker XVF3800 + XIAO ESP32-S3, mit
   On-Device-Wake-Word (microWakeWord) und WebSocket-Verbindung zur Bridge.
   Gebaut und per OTA übertragen über den ESPHome Device Builder in Home
   Assistant. **Keine Laufzeit-Kommunikation mit Home Assistant** (kein `api:`,
   keine HA-Aktionen, keine HA-Events).

```
Satellit (ESP32-S3)                Bridge-Server (Docker)                 Mistral
┌──────────────────┐   WebSocket   ┌──────────────────────────┐   HTTPS/WSS   ┌─────────────────────┐
│ microWakeWord    │ ────────────▶ │ STT-Realtime-WS          │ ────────────▶ │ Voxtral STT realtime│
│ (Okay Nabu)      │  PCM16 16 kHz │ (Turn-Detection)         │               │ (turn.start/end)    │
│                  │ ◀──────────── │        │                 │               └─────────────────────┘
│ LEDs, Sounds     │  TTS PCM      │        ▼                 │   SSE         ┌─────────────────────┐
│ XVF3800 DSP/AEC  │  24 kHz       │ Conversations-API        │ ────────────▶ │ dein Agent (v1)     │
└──────────────────┘               │ (stream, MCP Connector)  │               │ inkl. MCP-Tools     │
                                   │        │                 │               └─────────────────────┘
                                   │        ▼                 │   WSS         ┌─────────────────────┐
                                   │ TTS-Realtime-WS          │ ────────────▶ │ Voxtral TTS realtime│
                                   └──────────────────────────┘               └─────────────────────┘
```

## Inhalt

- [Schnellstart](#schnellstart)
- [Schritt 1: Mistral-Agent einrichten](#schritt-1-mistral-agent-einrichten)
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

# 3. Firmware: firmware/xvf3800-bridge.yaml im HA ESPHome Device Builder
#    anlegen (Details unten), substitutions anpassen, kompilieren, OTA flashen.
```

## Schritt 1: Mistral-Agent einrichten

Dein bestehender Agent aus dem neuen Mistral Studio (Build → Agents) ist **nicht**
über die Classic Agents API erreichbar — die Agent-ID ist ein plain UUID, v1-Agenten
haben das Format `ag_<hex>`, und `/v1/agents/completions` kennt nur das v1-System.
(Dein ursprünglicher Testaufruf scheiterte übrigens schon formal: `messages[0]`
braucht ein `role`-Feld, z. B. `{"role": "user", "content": "..."}` — der 422er
`union_tag_not_found`-Fehler kam daher, nicht von fehlenden Rechten.)

Lege den Agenten daher als **Classic-Agents-API-v1-Agenten** neu an. MCP bleibt
dabei vollständig agent-seitig: v1-Agenten unterstützen registrierte MCP-Server
als **Connector-Tools**, die Mistral serverseitig ausführt — die Bridge braucht
dafür keinen MCP-Client.

```bash
# 1. MCP-Server (z. B. Home Assistant MCP) als Connector registrieren:
#    Mistral Studio → Connectors → Register connector (URL des MCP-Servers).
#    Notiere die connector_id.

# 2. Agenten anlegen (einmalig):
curl https://api.mistral.ai/v1/agents \
  -H "Authorization: Bearer $MISTRAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "voice-assistant",
    "description": "Home voice assistant",
    "model": "mistral-small-latest",
    "instructions": "Du bist ein hilfreicher Sprachassistent für zu Hause. Antworte kurz und natürlich.",
    "tools": [
      {"type": "connector", "connector_id": "<deine-connector-id>"}
    ]
  }'
# → Antwort enthält "id": "ag_..." → als MISTRAL_AGENT_ID setzen.

# 3. Test (beachte das role-Feld!):
curl https://api.mistral.ai/v1/agents/completions \
  -H "Authorization: Bearer $MISTRAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"agent_id": "ag_...", "messages": [{"role": "user", "content": "Test"}]}'
```

Die Bridge nutzt für Gespräche die **Conversations-API** (`POST /v1/conversations`
mit `agent_id`, danach `POST /v1/conversations/{id}` pro Folge-Turn, jeweils
`stream: true`): Der Verlauf bleibt serverseitig, und Tool-Aufrufe (inkl. dei-
ner MCP-Connectoren) laufen komplett bei Mistral.

## Schritt 2: Bridge-Server starten

Voraussetzungen: Docker + Docker Compose.

```bash
cp .env.example .env
# .env bearbeiten: MISTRAL_API_KEY und MISTRAL_AGENT_ID (ag_...) eintragen.
# Produktiv: Werte aus dem Secret Manager injizieren (siehe unten), .env nicht committen.
docker compose up -d --build
docker compose ps                      # bridge muss "healthy" sein
curl http://localhost:8000/health      # {"status": "ok", ...}
```

Logs (inkl. Latenz-Metriken):

```bash
docker compose logs -f bridge
# metric wake_to_first_audio_ms=...      (Wake Word → erster TTS-Chunk am Satellit)
# metric turn_end_to_first_audio_ms=...  (Turn-Ende → erster Audio-Chunk)
# metric session_end reason=... duration_ms=... turns=...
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
   | `tts_sample_rate` | TTS-Downlink-Rate (wie `MISTRAL_TTS_SAMPLE_RATE`) | `24000` |
   | `barge_in` | Full-Duplex-Barge-in (AEC erforderlich) | `true` |
   | `follow_up_timeout_ms` | Follow-up-Fenster pro Session | `8000` |
   | `led_*` / `mic_mute_leds` | LED-Farben, Helligkeit, Mute-Positionen | siehe Datei |
   | `name` / `friendly_name` | Gerätename | `xvf3800-voice` |

5. **Kompilieren & OTA**: Im Builder „Install" → „Wirelessly" (OTA). Beim ersten
   Flash per USB, danach OTA. Voraussetzung: **ESPHome 2026.12+** (das Core-
   Package setzt `min_version: 2026.12.0`).

Hardware-Hinweise (aus dem Basis-Repo übernommen): Der XVF3800 ist I2S-Clock-
Master, der ESP32 läuft als I2S-Secondary (Slave); die XVF3800-Firmware-Version
wird beim Boot gelesen und ESPHome wartet darauf (on_boot-Logik in
`hardware.yaml`).

## Konfiguration: Env-Variablen

Alle Werte werden als Container-Env-Vars gesetzt; defaults stehen in
`.env.example`. Produktiv aus dem Secret Manager injizieren (siehe oben).

| Variable | Pflicht | Default | Beschreibung |
|---|---|---|---|
| `MISTRAL_API_KEY` | ja | — | Mistral API Key (nie im Repo) |
| `MISTRAL_AGENT_ID` | ja | — | v1-Agenten-ID (`ag_...`), niemals hard-coden |
| `MISTRAL_STT_MODEL` | nein | `voxtral-mini-transcribe-realtime-3` | STT-Realtime-Modell |
| `MISTRAL_TTS_MODEL` | nein | `voxtral-mini-tts-3-0` | TTS-Realtime-Modell |
| `MISTRAL_TTS_VOICE_ID` | nein | leer | TTS-Stimme (leer = Provider-Default) |
| `MISTRAL_TTS_RESPONSE_FORMAT` | nein | `pcm` | TTS-Ausgabeformat |
| `MISTRAL_TTS_SAMPLE_RATE` | nein | `24000` | TTS-PCM-Rate; wird dem Satelliten angesagt |
| `MISTRAL_SERVER_URL` | nein | `https://api.mistral.ai` | API-Basis-URL (Proxy/Tests) |
| `STT_LANGUAGE` | nein | leer | ISO-639-1 (z. B. `de`); leer = Auto-Detect |
| `STT_TARGET_STREAMING_DELAY_MS` | nein | `480` | STT-Speed/Accuracy-Tradeoff (80–1200, Vielfaches von 80) |
| `TURN_MIN_SILENCE_MS` | nein | `500` | Min. Pause vor Turn-Ende |
| `TURN_END_TIMEOUT_MS` | nein | `3000` | Max. Pause, dann Turn-Ende trotzdem |
| `TURN_START_THRESHOLD` | nein | `0.5` | Speech-Start-Schwelle (0–1) |
| `TURN_END_THRESHOLD` | nein | `0.33` | Sprech-End-Schwelle (0–1) |
| `TURN_EAGER_END_THRESHOLD` | nein | `0.5` | Eager-End-Schwelle (0–1) |
| `HOST` / `PORT` | nein | `0.0.0.0` / `8000` | Bind-Adresse im Container |
| `BRIDGE_PORT` | nein | `8000` | Publishter Host-Port (Compose) |
| `SATELLITE_SAMPLE_RATE` | nein | `16000` | Uplink-Rate (muss zur Firmware passen) |
| `SATELLITE_AUTH_TOKEN` | nein | leer | Shared Token; Satellit via `?token=` |
| `FOLLOW_UP_TIMEOUT_MS` | nein | `8000` | Follow-up-Fenster (pro Session vom Satellit überschreibbar) |
| `MAX_SESSION_DURATION_MS` | nein | `120000` | Hartes Session-Budget |
| `TURN_FLUSH_TIMEOUT_MS` | nein | `1000` | Wartezeit auf späte Transkript-Deltas nach Turn-Ende |
| `BARGE_IN` | nein | `true` | Barge-in aktiv (Turn.start unterbricht TTS) |
| `MISTRAL_CONNECT_ATTEMPTS` | nein | `3` | Connect-Versuche mit Exponential-Backoff |
| `MISTRAL_CONNECT_BACKOFF_BASE_MS` | nein | `500` | Backoff-Basis (500 ms, 1 s, 2 s, …) |
| `LOG_LEVEL` | nein | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `TURN_PORT` / `TURN_REALM` / `TURN_USER` / `TURN_PASSWORD` | nein | siehe `.env.example` | coturn (nur WebRTC-Roadmap, Profil `turn`) |

## Netzwerk / Firewall zwischen den Zonen

Aktuell (WebSocket-Transport):

| Richtung | Protokoll | Port | Zweck |
|---|---|---|---|
| Satellit → Bridge | TCP | `8000` (oder `BRIDGE_PORT`) | WebSocket `/api/ws` (Signaling + Audio, bidirektional) |
| Bridge → Internet | TCP 443 | `api.mistral.ai` | Mistral-API (HTTPS/WSS) |
| Admin → Bridge | TCP | `8000` | `/health`, Logs |

Regeln zwischen den Zonen: **Satelliten-Zone → Bridge-Zone, TCP 8000**
erlauben (established/return traffic automatisch). Kein UDP nötig.

**TURN-Fallback (Roadmap)**: Sobald der Satellit WebRTC spricht (siehe Roadmap),
wird der Media-Path UDP. Dann zusätzlich freigegeben:

| Richtung | Protokoll | Port | Zweck |
|---|---|---|---|
| Satellit ↔ Bridge | UDP | `50000–50100` (aiortc-Port-Range, konfigurierbar) | WebRTC-Media direkt |
| Satellit ↔ coturn | UDP/TCP | `3478` (+ Relay-Range `49160–49200/udp`) | TURN-Fallback, wenn direktes UDP blockiert ist |

coturn aktivieren: `docker compose --profile turn up -d` (Credentials via
`TURN_*`-Env-Vars aus dem Secret Manager).

**Reverse-Proxy/TLS (Option)**: Ein kommentiertes Caddy-Beispiel liegt in der
`docker-compose.yaml`. Hinter TLS-Proxy nutzt der Satellit `wss://...`.

## Testen

**Bridge allein** (ohne Satellit):

```bash
cd server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q                    # 6 Pipeline-Tests (Fakes)
.venv/bin/python -u tests/smoke_inprocess.py     # Health, Auth, WS-Lifecycle, Backoff
```

**End-to-End am Device** (Akzeptanzkritierien 3–5):

1. Wake Word sagen → LED wechselt auf „listening" (blau), Wake-Sound (optional).
2. Frage stellen → nach `< 2 s` (Ziel) erste Antwort-Audio; messbar im Bridge-Log:
   `metric wake_to_first_audio_ms=...`.
3. **Barge-in**: Während die Antwort läuft, weiter sprechen → Wiedergabe stoppt
   sofort (Bridge sendet `barge_in`, Satellit leert die Puffer), die neue Frage
   wird beantwortet.
4. **Gesprächsende**: Nach `follow_up_timeout_ms` ohne neue Sprache Closing-Log
   `metric session_end reason=follow_up_timeout ...`; WebSocket und beide
   Mistral-Sessions sind geschlossen (`active_sessions` im `/health` zurück auf 0).
5. **Stability**: WiFi aus → LED Fehlerzustand (rot blinkend); WiFi an →
   automatischer Reconnect mit Exponential-Backoff; kein Crash bei
   abgebrochener Verbindung.

## Satellit↔Bridge-Protokoll

Eine WebSocket-Verbindung pro Gespräch (pro Wake-Word-Event), Endpunkt
`/api/ws` (optional `?token=...`).

| Richtung | Typ | Inhalt |
|---|---|---|
| Satellit → Bridge | binary | PCM16LE mono, 16 kHz (Mikrofon-Uplink, kontinuierlich während der Session) |
| Satellit → Bridge | text | `{"type":"hello","follow_up_timeout_ms":N}` einmal pro Session; `{"type":"bye"}` bei lokalem Stop |
| Bridge → Satellit | binary | TTS-Audio PCM16LE mono, Rate aus `session_start` (Streaming Playback: sofort abspielen) |
| Bridge → Satellit | text | `session_start`, `phase` (listening/thinking/speaking/idle/error), `barge_in`, `end` (reason), `error` |

Session-Lifecycle: Wake Word → Satellit öffnet WS → Bridge verbindet STT- und
TTS-WebSocket zur Mistral-API (parallel, mit Backoff) → Audio fließt →
`turn.end` löst den Agenten-Turn aus (Conversations-API, streaming) → Token-
Deltas gehen als `input_text.append` an TTS → `speech.audio.delta` werden
sofort als Binary-Frames weitergereicht. Barge-in: `turn.start` während der
Antwort → Bridge bricht den Agenten-Stream ab, schließt den TTS-WebSocket
(Generation serverseitig abgebrochen), sendet `barge_in`; der Satellit leert
Playback-Puffer und Speaker-Kette. Ende: Follow-up-Timeout, Max-Dauer,
`bye`/Disconnect oder Fehler → beide Mistral-WebSockets und alle Tasks werden
geschlossen (keine Zombie-Sessions).

## Roadmap: WebRTC-Transport

Entschieden wurde: **erst WebSocket, WebRTC später**. Der WebRTC-Ausbau
(aiortc auf der Bridge, `POST /api/offer`-SDP-Exchange, Opus) ist vorbereitet
durch:

- die klar getrennte Transportschicht: `session.py` orchestriert die Pipeline,
  das Satelliten-Protokoll ist in `protocol.py` kapselt; ein WebRTC-Transport
  (`server/app/webrtc.py` mit aiortc) kann die WebSocket-Schicht ersetzen,
  ohne die Mistral-Pipeline anzufassen.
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
- **Agent muss als v1-Agent neu angelegt werden** (Schritt 1) — das neue Studio-
  Build-System ist nicht über `/v1/agents/completions` erreichbar, und die
  Voice-Agents-API akzeptiert keine Studio-Chat-Agenten als LLM-Stufe
  (dort nur Modellname; Transport LiveKit-basiert).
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
- **Barge-in während des Agenten-Streamings**: Ein abgebrochener Turn kann
  serverseitig halb in der Conversation-History landen; die nächste Frage
  baut darauf auf. Für v1 akzeptiert, ggf. später mit explizitem
  „Abbruch“-Eintrag verfeinern.
- **Getestet**: Server-Pipeline (6 Tests + Smoke-Test), komplettes Firmware-
  Compile (ESPHome 2026.12.2, ESP32-S3, RAM 39 %, Flash 62 %). **Nicht
  getestet**: echter Mistral-API-Call mit gültigem Key (hier kein Key
  vorhanden), `docker compose up` (Docker-Daemon lief in der Build-Umgebung
  nicht), OTA-Flash und Audio auf echter Hardware. Diese Schritte bitte auf
  deiner Seite verifizieren.

## Projektstruktur

```
├── docker-compose.yaml          # Bridge (+ optional coturn, Profil "turn")
├── .env.example                 # Env-Referenz (Doku, keine echten Werte)
├── server/
│   ├── Dockerfile, requirements.txt, requirements-dev.txt, pytest.ini
│   ├── app/
│   │   ├── main.py              # FastAPI: /health, /api/ws, Session-Registry
│   │   ├── config.py            # 12-Factor Env-Config (pydantic-settings)
│   │   ├── protocol.py          # Satellit↔Bridge-Protokoll
│   │   ├── mistral_clients.py  # STT/TTS-Realtime-WS + Exponential-Backoff
│   │   ├── agent.py             # Conversations-API (streaming, v1-Agent)
│   │   └── session.py           # Pipeline-Orchestrierung, Barge-in, Metriken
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
