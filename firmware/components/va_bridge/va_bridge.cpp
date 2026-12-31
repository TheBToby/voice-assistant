#include "va_bridge.h"

#include "esphome/core/helpers.h"
#include "esphome/core/log.h"
#include "esphome/components/audio/audio.h"

#include <algorithm>
#include <cstdio>
#include <cstring>

#include <esp_websocket_client.h>
#include <esp_event.h>
#include <esp_heap_caps.h>

namespace esphome {
namespace va_bridge {

static const char *const TAG = "va_bridge";

// esp-idf event registration takes a C function pointer; recover the
// VaBridge instance from the user_data slot.
static void ws_event_trampoline(void *handler_args, esp_event_base_t /*base*/,
                                int32_t event_id, void *event_data) {
  auto *self = static_cast<VaBridge *>(handler_args);
  if (self != nullptr) {
    self->on_ws_event(event_id, event_data);
  }
}

// Minimal extraction for flat JSON control messages, with optional JSON whitespace.
static void skip_json_whitespace(const std::string &msg, size_t &p) {
  while (p < msg.size() &&
         (msg[p] == ' ' || msg[p] == '\t' || msg[p] == '\r' || msg[p] == '\n')) {
    p++;
  }
}

static bool find_json_value(const std::string &msg, const char *key, size_t &p) {
  size_t search_from = 0;
  const size_t key_length = std::strlen(key);
  while (search_from < msg.size()) {
    p = msg.find(key, search_from);
    if (p == std::string::npos) return false;
    size_t cursor = p + key_length;
    skip_json_whitespace(msg, cursor);
    if (cursor < msg.size() && msg[cursor] == ':') {
      p = cursor + 1;
      skip_json_whitespace(msg, p);
      return p < msg.size();
    }
    search_from = p + key_length;
  }
  return false;
}

static bool parse_string_after_key(const std::string &msg, const char *key, std::string &out) {
  size_t p = 0;
  if (!find_json_value(msg, key, p) || msg[p] != '"') return false;
  p++;
  size_t end = msg.find('"', p);
  if (end == std::string::npos) return false;
  out.assign(msg.data() + p, end - p);
  return true;
}

static bool parse_uint_after_key(const std::string &msg, const char *key, uint32_t &out) {
  size_t p = 0;
  if (!find_json_value(msg, key, p)) return false;
  uint32_t v = 0;
  bool any = false;
  while (p < msg.size() && msg[p] >= '0' && msg[p] <= '9') {
    v = v * 10u + static_cast<uint32_t>(msg[p] - '0');
    p++;
    any = true;
  }
  if (!any) return false;
  out = v;
  return true;
}

void VaBridge::setup() {
  if (this->mic_source_ == nullptr || this->speaker_ == nullptr) {
    ESP_LOGE(TAG, "microphone and speaker are required");
    this->mark_failed();
    return;
  }

  this->mic_buf_ = static_cast<uint8_t *>(heap_caps_malloc(kMicBufBytes, MALLOC_CAP_SPIRAM));
  this->audio_buf_ = static_cast<uint8_t *>(heap_caps_malloc(kAudioBufBytes, MALLOC_CAP_SPIRAM));
  this->ws_send_mutex_ = xSemaphoreCreateMutex();
  if (this->mic_buf_ == nullptr || this->audio_buf_ == nullptr || this->ws_send_mutex_ == nullptr) {
    ESP_LOGE(TAG, "failed to allocate buffers (PSRAM required)");
    this->mark_failed();
    return;
  }

  // Playback drain task: pushes received TTS audio into the speaker chain
  // independently of the main loop, so realtime audio never starves.
  BaseType_t ok = xTaskCreatePinnedToCore(
      [](void *arg) { static_cast<VaBridge *>(arg)->audio_task_(); },
      "va_bridge_audio", 4096, this, 11, &this->audio_task_handle_, tskNO_AFFINITY);
  if (ok != pdPASS) {
    ESP_LOGE(TAG, "failed to start audio task");
    this->mark_failed();
    return;
  }

  // Microphone uplink task: sends queued mic chunks as binary WS frames.
  ok = xTaskCreatePinnedToCore(
      [](void *arg) { static_cast<VaBridge *>(arg)->mic_tx_task_(); },
      "va_bridge_mic", 4096, this, 6, &this->mic_task_handle_, tskNO_AFFINITY);
  if (ok != pdPASS) {
    ESP_LOGE(TAG, "failed to start mic task");
    this->mark_failed();
    return;
  }

  this->mic_source_->add_data_callback(
      [this](const microphone::AudioCapture &capture) { this->on_mic_data_(capture); });

  this->setup_complete_ = true;
  ESP_LOGI(TAG, "va_bridge ready (url configured: %s)", this->url_.empty() ? "no" : "yes");
}

void VaBridge::dump_config() {
  ESP_LOGCONFIG(TAG, "VA Bridge:");
  ESP_LOGCONFIG(TAG, "  URL: %s", this->url_.c_str());
  ESP_LOGCONFIG(TAG, "  Token: %s", this->token_.empty() ? "not set" : "set");
  ESP_LOGCONFIG(TAG, "  Barge-in (full duplex): %s", YESNO(this->barge_in_));
  ESP_LOGCONFIG(TAG, "  Downlink sample rate: %u Hz", (unsigned) this->playback_sample_rate_);
  ESP_LOGCONFIG(TAG, "  Connected: %s", YESNO(this->ws_connected_));
  ESP_LOGCONFIG(TAG, "  Streaming: %s", YESNO(this->streaming_));
}

void VaBridge::loop() {
  // Mic starvation warning while a session is live.
  if (this->streaming_ && this->ws_connected_ && !this->uplink_blocked_() &&
      this->mic_source_ != nullptr) {
    const uint32_t now = millis();
    if (this->last_mic_frame_ms_ != 0 && now - this->last_mic_frame_ms_ > 1000 &&
        now - this->mic_warn_ms_ > 5000) {
      ESP_LOGW(TAG, "mic uplink: no frames for %u ms while streaming",
               (unsigned) (now - this->last_mic_frame_ms_));
      this->mic_warn_ms_ = now;
    }
  }
}

// ------------------------------------------------------------------ session

void VaBridge::start_session() {
  if (!this->setup_complete_) {
    ESP_LOGW(TAG, "start_session ignored: component not ready");
    return;
  }
  if (this->streaming_ || this->start_pending_) {
    ESP_LOGW(TAG, "start_session ignored: session already active");
    return;
  }
  ESP_LOGI(TAG, "starting session");
  this->start_pending_ = true;
  this->reconnect_attempts_ = 0;
  this->reconnect_delay_ms_ = 1000;
  if (!this->ws_connected_) {
    this->connect_();
  } else {
    this->begin_streaming_();
  }
}

void VaBridge::stop_session() {
  if (!this->streaming_ && !this->ws_connected_ && !this->start_pending_) {
    return;
  }
  ESP_LOGI(TAG, "stopping session (local)");
  this->start_pending_ = false;
  this->end_streaming_();
  this->flush_playback_();
  if (this->ws_connected_) {
    this->ws_send_text_(R"({"type":"bye"})", 15);
  }
  this->close_ws_();
  for (auto *t : this->end_triggers_) {
    t->trigger(std::string("local_stop"));
  }
}

void VaBridge::begin_streaming_() {
  this->start_pending_ = false;
  this->streaming_ = true;
  this->agent_speaking_ = false;
  this->clear_mic_queue_();
  this->playback_started_ = false;
  this->playback_first_byte_ms_ = 0;
  this->last_mic_frame_ms_ = millis();

  // Tell the resampler speaker what format the downlink arrives in; the
  // resampler converts to its configured output rate for the mixer.
  if (this->speaker_ != nullptr) {
    audio::AudioStreamInfo info(/*bits_per_sample=*/16, /*channels=*/1,
                                /*sample_rate=*/this->playback_sample_rate_);
    this->speaker_->set_audio_stream_info(info);
    this->speaker_->start();
  }
  this->mic_source_->start();

  // Session hello: tells the bridge the per-session follow-up listening window
  // (configured via the `follow_up_timeout_ms` YAML option / substitution).
  char hello[96];
  int n = snprintf(hello, sizeof(hello),
                   R"({"type":"hello","follow_up_timeout_ms":%u})",
                   (unsigned) this->follow_up_timeout_ms_);
  this->ws_send_text_(hello, n);

  for (auto *t : this->phase_triggers_) {
    t->trigger(std::string("listening"));
  }
}

void VaBridge::end_streaming_() {
  this->streaming_ = false;
  this->start_pending_ = false;
  this->agent_speaking_ = false;
  if (this->mic_source_ != nullptr) {
    this->mic_source_->stop();
  }
  this->clear_mic_queue_();
}

void VaBridge::clear_mic_queue_() {
  portENTER_CRITICAL(&this->mic_mux_);
  this->mic_head_ = 0;
  this->mic_fill_ = 0;
  portEXIT_CRITICAL(&this->mic_mux_);
}

// ------------------------------------------------------------------ websocket

void VaBridge::connect_() {
  if (this->ws_handle_ != nullptr) {
    return;
  }
  std::string uri = this->url_;
  std::string authorization;
  if (!this->token_.empty()) {
    authorization = "Authorization: Bearer " + this->token_ + "\r\n";
  }

  esp_websocket_client_config_t cfg = {};
  cfg.uri = uri.c_str();
  cfg.headers = authorization.empty() ? nullptr : authorization.c_str();
  cfg.buffer_size = 2048;
  cfg.task_stack = 6144;
  cfg.disable_auto_reconnect = true;
  cfg.network_timeout_ms = 10000;

  esp_websocket_client_handle_t client = esp_websocket_client_init(&cfg);
  if (client == nullptr) {
    ESP_LOGE(TAG, "esp_websocket_client_init failed");
    this->schedule_reconnect_();
    return;
  }
  this->ws_handle_ = client;
  esp_websocket_register_events(client, WEBSOCKET_EVENT_ANY, ws_event_trampoline, this);
  if (esp_websocket_client_start(client) != ESP_OK) {
    ESP_LOGE(TAG, "esp_websocket_client_start failed");
    esp_websocket_client_destroy(client);
    this->ws_handle_ = nullptr;
    this->schedule_reconnect_();
  }
}

void VaBridge::close_ws_() {
  this->cancel_timeout("va_bridge_reconnect");
  auto *client = static_cast<esp_websocket_client_handle_t>(this->ws_handle_);
  this->ws_handle_ = nullptr;
  this->ws_connected_ = false;
  if (client != nullptr) {
    this->defer([client]() {
      esp_websocket_client_stop(client);
      esp_websocket_client_destroy(client);
    });
  }
}

void VaBridge::schedule_reconnect_() {
  if (this->reconnect_attempts_ >= kMaxReconnectAttempts) {
    ESP_LOGE(TAG, "giving up reconnecting after %u attempts", (unsigned) this->reconnect_attempts_);
    this->start_pending_ = false;
    for (auto *t : this->error_triggers_) {
      t->trigger(std::string("connect_failed"));
    }
    return;
  }
  this->reconnect_attempts_++;
  uint32_t delay = this->reconnect_delay_ms_;
  ESP_LOGW(TAG, "reconnecting in %u ms (attempt %u)", (unsigned) delay,
           (unsigned) this->reconnect_attempts_);
  this->reconnect_delay_ms_ = std::min(delay * 2, kMaxReconnectDelayMs);
  this->set_timeout("va_bridge_reconnect", delay, [this]() {
    if (this->start_pending_ || this->streaming_) {
      this->connect_();
    }
  });
}

void VaBridge::on_ws_event(int32_t event_id, void *event_data) {
  auto *data = static_cast<esp_websocket_event_data_t *>(event_data);
  if (data != nullptr && data->client != nullptr &&
      data->client != static_cast<esp_websocket_client_handle_t>(this->ws_handle_)) {
    ESP_LOGD(TAG, "ignored event from stale websocket client");
    return;
  }
  switch (event_id) {
    case WEBSOCKET_EVENT_CONNECTED: {
      ESP_LOGI(TAG, "websocket connected");
      this->ws_connected_ = true;
      this->reconnect_attempts_ = 0;
      this->reconnect_delay_ms_ = 1000;
      if (this->start_pending_) {
        this->begin_streaming_();
      }
      break;
    }
    case WEBSOCKET_EVENT_DISCONNECTED: {
      ESP_LOGW(TAG, "websocket disconnected");
      bool was_streaming = this->streaming_;
      bool retry = was_streaming || this->start_pending_;
      this->close_ws_();
      if (was_streaming) {
        // Unexpected loss mid-conversation: the bridge has already closed its
        // Mistral session. Report the error, then reconnect with backoff; the
        // reconnect starts a fresh conversation automatically.
        this->end_streaming_();
        this->start_pending_ = true;  // auto-restart on reconnect
        for (auto *t : this->error_triggers_) {
          t->trigger(std::string("connection_lost"));
        }
        for (auto *t : this->end_triggers_) {
          t->trigger(std::string("connection_lost"));
        }
      }
      if (retry) {
        this->start_pending_ = true;
        this->schedule_reconnect_();
      }
      break;
    }
    case WEBSOCKET_EVENT_DATA: {
      if (data == nullptr) {
        break;
      }
      if (data->op_code == WS_TRANSPORT_OPCODES_TEXT) {
        // Control messages are small and arrive unfragmented in practice;
        // guard against fragmentation anyway.
        if (data->payload_len != data->data_len) {
          ESP_LOGW(TAG, "fragmented text message ignored (%u/%u)",
                   (unsigned) data->data_len, (unsigned) data->payload_len);
          break;
        }
        std::string msg(reinterpret_cast<const char *>(data->data_ptr), data->data_len);
        this->handle_text_message_(msg);
      } else if (data->op_code == WS_TRANSPORT_OPCODES_BINARY) {
        // TTS audio chunk: queue for the playback drain task. Fragments are
        // appended in order (payload_offset tracks the position).
        if (data->data_len == 0) {
          break;
        }
        this->ring_push_(this->audio_buf_, kAudioBufBytes, &this->audio_head_,
                         &this->audio_fill_, &this->audio_mux_,
                         reinterpret_cast<const uint8_t *>(data->data_ptr),
                         data->data_len);
        if (!this->playback_started_ && this->playback_first_byte_ms_ == 0) {
          this->playback_first_byte_ms_ = millis();
        }
      }
      break;
    }
    case WEBSOCKET_EVENT_ERROR:
      ESP_LOGW(TAG, "websocket error");
      break;
    default:
      break;
  }
}

void VaBridge::handle_text_message_(const std::string &msg) {
  std::string type;
  if (!parse_string_after_key(msg, "\"type\"", type)) {
    ESP_LOGW(TAG, "invalid bridge control message: %s", msg.c_str());
    return;
  }
  if (type == "session_start") {
    uint32_t rate = 0;
    if (parse_uint_after_key(msg, "\"tts_sample_rate\"", rate) && rate >= 8000 && rate <= 48000) {
      if (rate != this->playback_sample_rate_) {
        ESP_LOGE(TAG, "session_start sample rate %u does not match configured rate %u",
                 (unsigned) rate, (unsigned) this->playback_sample_rate_);
        this->stop_session();
        for (auto *t : this->error_triggers_) {
          t->trigger(std::string("sample_rate_mismatch"));
        }
        return;
      }
      ESP_LOGI(TAG, "session_start: tts_sample_rate=%u", (unsigned) rate);
    }
  } else if (type == "phase") {
    std::string phase;
    if (parse_string_after_key(msg, "\"phase\"", phase)) {
      ESP_LOGD(TAG, "phase: %s", phase.c_str());
      bool speaking = phase == "speaking";
      bool was_speaking = this->agent_speaking_.exchange(speaking);
      if (speaking && !was_speaking && !this->barge_in_) {
        this->clear_mic_queue_();
      }
      for (auto *t : this->phase_triggers_) {
        t->trigger(phase);
      }
    }
  } else if (type == "barge_in") {
    if (this->barge_in_) {
      ESP_LOGI(TAG, "barge-in: flushing playback");
      this->flush_playback_();
    } else {
      ESP_LOGD(TAG, "barge-in ignored: disabled in firmware");
    }
  } else if (type == "end") {
    std::string reason;
    parse_string_after_key(msg, "\"reason\"", reason);
    ESP_LOGI(TAG, "session end from bridge: %s", reason.c_str());
    this->end_streaming_();
    this->close_ws_();
    for (auto *t : this->end_triggers_) {
      t->trigger(reason);
    }
  } else if (type == "error") {
    std::string message;
    parse_string_after_key(msg, "\"message\"", message);
    ESP_LOGW(TAG, "bridge error: %s", message.c_str());
    for (auto *t : this->error_triggers_) {
      t->trigger(message);
    }
  }
}

void VaBridge::flush_playback_() {
  portENTER_CRITICAL(&this->audio_mux_);
  this->audio_head_ = 0;
  this->audio_fill_ = 0;
  portEXIT_CRITICAL(&this->audio_mux_);
  this->playback_started_ = false;
  this->playback_first_byte_ms_ = 0;
  // The next audio block restarts the speaker after the asynchronous stop.
  if (this->speaker_ != nullptr && !this->speaker_->is_stopped()) {
    this->speaker_->stop();
  }
}

// ------------------------------------------------------------------ uplink

void VaBridge::on_mic_data_(const microphone::AudioCapture &capture) {
  if (!this->streaming_ || !this->ws_connected_ || this->uplink_blocked_()) {
    return;
  }
  this->last_mic_frame_ms_ = millis();
  // capture.data is only valid during the callback: copy into the tx ring.
  this->ring_push_(this->mic_buf_, kMicBufBytes, &this->mic_head_, &this->mic_fill_,
                   &this->mic_mux_, capture.data.data(), capture.data.size());
}

void VaBridge::mic_tx_task_() {
  uint8_t chunk[kMicTxChunkBytes];
  while (true) {
    if (!this->streaming_ || !this->ws_connected_ || this->ws_handle_ == nullptr) {
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }
    if (this->uplink_blocked_()) {
      this->clear_mic_queue_();
      vTaskDelay(pdMS_TO_TICKS(2));
      continue;
    }
    size_t len = this->ring_pop_(this->mic_buf_, kMicBufBytes, &this->mic_head_,
                                 &this->mic_fill_, &this->mic_mux_, chunk, sizeof(chunk));
    if (len == 0) {
      vTaskDelay(pdMS_TO_TICKS(2));
      continue;
    }
    if (this->uplink_blocked_()) {
      this->clear_mic_queue_();
      continue;
    }
    int sent = this->ws_send_bin_(reinterpret_cast<const char *>(chunk), (int) len);
    if (sent != (int) len) {
      // Link congested: drop the oldest queued audio to stay realtime.
      portENTER_CRITICAL(&this->mic_mux_);
      if (this->mic_fill_ > kMicBufBytes / 2) {
        size_t drop = kMicTxChunkBytes;
        this->mic_head_ = (this->mic_head_ + drop) % kMicBufBytes;
        this->mic_fill_ -= drop;
      }
      portEXIT_CRITICAL(&this->mic_mux_);
      vTaskDelay(pdMS_TO_TICKS(5));
    }
  }
}

// ------------------------------------------------------------------ downlink

void VaBridge::audio_task_() {
  while (true) {
    bool did_work = false;
    for (uint8_t i = 0; i < 8; i++) {
      if (!this->drain_audio_()) {
        break;
      }
      did_work = true;
    }
    vTaskDelay(pdMS_TO_TICKS(did_work ? 1 : 5));
  }
}

bool VaBridge::drain_audio_() {
  if (this->speaker_ == nullptr) {
    return false;
  }
  size_t fill;
  portENTER_CRITICAL(&this->audio_mux_);
  fill = this->audio_fill_;
  portEXIT_CRITICAL(&this->audio_mux_);
  if (fill == 0) {
    return false;
  }

  // Jitter prebuffer: hold the first bytes briefly so network jitter does not
  // starve the speaker chain (audible crackle), with a hard deadline.
  if (!this->playback_started_) {
    const uint32_t now = millis();
    if (this->playback_first_byte_ms_ == 0) {
      this->playback_first_byte_ms_ = now;
    }
    uint32_t buffered_ms = (uint32_t) ((fill * 1000UL) /
                                       (this->playback_sample_rate_ * 2UL));
    if (buffered_ms < kPlaybackPrebufferMs &&
        now - this->playback_first_byte_ms_ < kPlaybackPrebufferDeadlineMs) {
      return false;
    }
  }

  uint8_t chunk[1024];
  size_t len = this->ring_pop_(this->audio_buf_, kAudioBufBytes, &this->audio_head_,
                               &this->audio_fill_, &this->audio_mux_, chunk, sizeof(chunk));
  if (len == 0) {
    return false;
  }
  size_t accepted = this->speaker_->play(chunk, len, pdMS_TO_TICKS(100));
  if (accepted > 0 && !this->playback_started_) {
    this->playback_started_ = true;
    ESP_LOGI(TAG, "playback started: %u Hz", (unsigned) this->playback_sample_rate_);
  }
  if (accepted < len) {
    // Speaker chain full: re-queue the rest at the head.
    portENTER_CRITICAL(&this->audio_mux_);
    size_t rest = len - accepted;
    if (this->audio_fill_ + rest <= kAudioBufBytes) {
      size_t head = (this->audio_head_ + kAudioBufBytes - rest) % kAudioBufBytes;
      size_t first = std::min(rest, kAudioBufBytes - head);
      std::memcpy(this->audio_buf_ + head, chunk + accepted, first);
      if (rest > first) {
        std::memcpy(this->audio_buf_, chunk + accepted + first, rest - first);
      }
      this->audio_head_ = head;
      this->audio_fill_ += rest;
    }
    portEXIT_CRITICAL(&this->audio_mux_);
    return false;
  }
  return true;
}

// ------------------------------------------------------------------ helpers

int VaBridge::ws_send_bin_(const char *data, int len) {
  auto *client = static_cast<esp_websocket_client_handle_t>(this->ws_handle_);
  if (client == nullptr || !this->ws_connected_) {
    return -1;
  }
  if (xSemaphoreTake(this->ws_send_mutex_, pdMS_TO_TICKS(100)) != pdTRUE) {
    return -1;
  }
  int sent = esp_websocket_client_send_bin(client, data, len, pdMS_TO_TICKS(200));
  xSemaphoreGive(this->ws_send_mutex_);
  return sent;
}

int VaBridge::ws_send_text_(const char *data, int len) {
  auto *client = static_cast<esp_websocket_client_handle_t>(this->ws_handle_);
  if (client == nullptr || !this->ws_connected_) {
    return -1;
  }
  if (xSemaphoreTake(this->ws_send_mutex_, pdMS_TO_TICKS(100)) != pdTRUE) {
    return -1;
  }
  int sent = esp_websocket_client_send_text(client, data, len, pdMS_TO_TICKS(200));
  xSemaphoreGive(this->ws_send_mutex_);
  return sent;
}

size_t VaBridge::ring_push_(uint8_t *buf, size_t capacity, size_t *head, size_t *fill,
                            portMUX_TYPE *mux, const uint8_t *data, size_t len) {
  portENTER_CRITICAL(mux);
  size_t writable = capacity - *fill;
  if (len > writable) {
    // Drop the oldest bytes to make room (keep the stream realtime).
    size_t drop = len - writable;
    *head = (*head + drop) % capacity;
    *fill -= drop;
  }
  size_t tail = (*head + *fill) % capacity;
  size_t first = std::min(len, capacity - tail);
  std::memcpy(buf + tail, data, first);
  if (len > first) {
    std::memcpy(buf, data + first, len - first);
  }
  *fill += len;
  portEXIT_CRITICAL(mux);
  return len;
}

size_t VaBridge::ring_pop_(uint8_t *buf, size_t capacity, size_t *head, size_t *fill,
                           portMUX_TYPE *mux, uint8_t *out, size_t max_len) {
  portENTER_CRITICAL(mux);
  size_t len = std::min(*fill, max_len);
  if (len > 0) {
    size_t first = std::min(len, capacity - *head);
    std::memcpy(out, buf + *head, first);
    if (len > first) {
      std::memcpy(out + first, buf, len - first);
    }
    *head = (*head + len) % capacity;
    *fill -= len;
  }
  portEXIT_CRITICAL(mux);
  return len;
}

}  // namespace va_bridge
}  // namespace esphome
