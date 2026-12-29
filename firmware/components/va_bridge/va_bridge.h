#pragma once

#include "esphome/core/component.h"
#include "esphome/core/automation.h"
#include "esphome/components/microphone/microphone_source.h"
#include "esphome/components/speaker/speaker.h"

#include <atomic>
#include <cstdint>
#include <string>
#include <vector>

#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <freertos/task.h>

namespace esphome {
namespace va_bridge {

class OnPhaseTrigger;
class OnEndTrigger;
class OnErrorTrigger;

/// Satellite link to the voice-assistant bridge (one WebSocket per conversation).
///
/// Usage from YAML:
///   - `va_bridge.start: <id>` opens the connection and starts streaming
///     (call on wake-word detection)
///   - `va_bridge.stop: <id>` sends "bye" and closes the connection
///   - `on_phase` / `on_end` / `on_error` triggers receive std::string args
class VaBridge : public Component {
 public:
  void set_url(const std::string &url) { this->url_ = url; }
  void set_token(const std::string &token) { this->token_ = token; }
  void set_barge_in(bool barge_in) { this->barge_in_ = barge_in; }
  void set_sample_rate(uint32_t rate) { this->playback_sample_rate_ = rate; }
  void set_follow_up_timeout_ms(uint32_t ms) { this->follow_up_timeout_ms_ = ms; }
  void set_microphone_source(microphone::MicrophoneSource *mic) { this->mic_source_ = mic; }
  void set_speaker(speaker::Speaker *spk) { this->speaker_ = spk; }

  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::AFTER_CONNECTION; }

  /// Open the WebSocket (if needed) and start a conversation.
  void start_session();
  /// End the conversation locally ("bye") and close the WebSocket.
  void stop_session();
  bool is_connected() const { return this->ws_connected_; }
  bool is_streaming() const { return this->streaming_; }
  bool is_session_active() const {
    return this->start_pending_ || this->streaming_ || this->ws_connected_;
  }

  // Called by the esp_websocket_client event trampoline.
  void on_ws_event(int32_t event_id, void *event_data);

  // Trigger registration (the trigger subclasses register themselves here).
  void add_on_phase_trigger(OnPhaseTrigger *t) { this->phase_triggers_.push_back(t); }
  void add_on_end_trigger(OnEndTrigger *t) { this->end_triggers_.push_back(t); }
  void add_on_error_trigger(OnErrorTrigger *t) { this->error_triggers_.push_back(t); }

 protected:
  void connect_();
  void close_ws_();
  void begin_streaming_();
  void end_streaming_();
  void schedule_reconnect_();
  void on_mic_data_(const microphone::AudioCapture &capture);
  void mic_tx_task_();
  void audio_task_();
  bool drain_audio_();
  void handle_text_message_(const std::string &msg);
  void flush_playback_();
  void clear_mic_queue_();
  bool uplink_blocked_() const { return !this->barge_in_ && this->agent_speaking_; }

  int ws_send_bin_(const char *data, int len);
  int ws_send_text_(const char *data, int len);

  // Ring buffer helpers (single producer / single consumer, critical sections).
  size_t ring_push_(uint8_t *buf, size_t capacity, size_t *head, size_t *fill,
                    portMUX_TYPE *mux, const uint8_t *data, size_t len);
  size_t ring_pop_(uint8_t *buf, size_t capacity, size_t *head, size_t *fill,
                   portMUX_TYPE *mux, uint8_t *out, size_t max_len);

  std::string url_;
  std::string token_;
  bool barge_in_{false};
  uint32_t follow_up_timeout_ms_{8000};

  microphone::MicrophoneSource *mic_source_{nullptr};
  speaker::Speaker *speaker_{nullptr};

  void *ws_handle_{nullptr};
  std::atomic<bool> ws_connected_{false};
  std::atomic<bool> streaming_{false};
  std::atomic<bool> agent_speaking_{false};
  bool start_pending_{false};
  bool setup_complete_{false};

  SemaphoreHandle_t ws_send_mutex_{nullptr};

  // Microphone uplink ring (PSRAM).
  uint8_t *mic_buf_{nullptr};
  size_t mic_head_{0};
  size_t mic_fill_{0};
  portMUX_TYPE mic_mux_ = portMUX_INITIALIZER_UNLOCKED;
  TaskHandle_t mic_task_handle_{nullptr};

  // TTS downlink playback ring (PSRAM).
  uint8_t *audio_buf_{nullptr};
  size_t audio_head_{0};
  size_t audio_fill_{0};
  portMUX_TYPE audio_mux_ = portMUX_INITIALIZER_UNLOCKED;
  TaskHandle_t audio_task_handle_{nullptr};
  uint32_t playback_sample_rate_{24000};
  bool playback_started_{false};
  uint32_t playback_first_byte_ms_{0};

  // Reconnect with exponential backoff after an unexpected disconnect.
  uint32_t reconnect_delay_ms_{1000};
  uint8_t reconnect_attempts_{0};

  uint32_t last_mic_frame_ms_{0};
  uint32_t mic_warn_ms_{0};

  std::vector<OnPhaseTrigger *> phase_triggers_;
  std::vector<OnEndTrigger *> end_triggers_;
  std::vector<OnErrorTrigger *> error_triggers_;

  static constexpr size_t kMicBufBytes = 8192;
  static constexpr size_t kAudioBufBytes = 32768;
  static constexpr size_t kMicTxChunkBytes = 640;  // 20 ms PCM16 mono @ 16 kHz
  static constexpr uint32_t kPlaybackPrebufferMs = 120;
  static constexpr uint32_t kPlaybackPrebufferDeadlineMs = 400;
  static constexpr uint8_t kMaxReconnectAttempts = 5;
  static constexpr uint32_t kMaxReconnectDelayMs = 30000;
};

class OnPhaseTrigger : public Trigger<std::string> {
 public:
  explicit OnPhaseTrigger(VaBridge *parent) { parent->add_on_phase_trigger(this); }
};
class OnEndTrigger : public Trigger<std::string> {
 public:
  explicit OnEndTrigger(VaBridge *parent) { parent->add_on_end_trigger(this); }
};
class OnErrorTrigger : public Trigger<std::string> {
 public:
  explicit OnErrorTrigger(VaBridge *parent) { parent->add_on_error_trigger(this); }
};

template<typename... Ts> class StartAction : public Action<Ts...> {
 public:
  explicit StartAction(VaBridge *parent) : parent_(parent) {}

 protected:
  void play(const Ts &...x) override { this->parent_->start_session(); }
  VaBridge *parent_;
};

template<typename... Ts> class StopAction : public Action<Ts...> {
 public:
  explicit StopAction(VaBridge *parent) : parent_(parent) {}

 protected:
  void play(const Ts &...x) override { this->parent_->stop_session(); }
  VaBridge *parent_;
};

template<typename... Ts> class ConnectedCondition : public Condition<Ts...> {
 public:
  explicit ConnectedCondition(VaBridge *parent) : parent_(parent) {}
  bool check(const Ts &...x) override { return this->parent_->is_connected(); }

 protected:
  VaBridge *parent_;
};

}  // namespace va_bridge
}  // namespace esphome
