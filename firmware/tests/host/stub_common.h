#pragma once
#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string>
#include <utility>
#include <vector>

using TickType_t = uint32_t;
using BaseType_t = int;
using UBaseType_t = unsigned int;
using TaskHandle_t = void *;
using SemaphoreHandle_t = void *;
struct portMUX_TYPE {};
#define portMUX_INITIALIZER_UNLOCKED {}
#define portENTER_CRITICAL(mux) ((void) (mux))
#define portEXIT_CRITICAL(mux) ((void) (mux))
#define pdMS_TO_TICKS(ms) (ms)
#define pdPASS 1
#define pdTRUE 1
#define tskNO_AFFINITY 0
inline void vTaskDelay(TickType_t) {}
inline BaseType_t xTaskCreatePinnedToCore(void (*)(void *), const char *, uint32_t, void *, UBaseType_t, TaskHandle_t *, BaseType_t) { return 0; }
inline SemaphoreHandle_t xSemaphoreCreateMutex() { return nullptr; }
inline BaseType_t xSemaphoreTake(SemaphoreHandle_t, TickType_t) { return pdTRUE; }
inline BaseType_t xSemaphoreGive(SemaphoreHandle_t) { return pdTRUE; }
inline uint32_t fake_millis = 0;
inline uint32_t millis() { return fake_millis; }
#define YESNO(value) ((value) ? "YES" : "NO")
#define ESP_LOGE(...) ((void) 0)
#define ESP_LOGW(...) ((void) 0)
#define ESP_LOGI(...) ((void) 0)
#define ESP_LOGD(...) ((void) 0)
#define ESP_LOGCONFIG(...) ((void) 0)

namespace esphome {
namespace audio {
class AudioStreamInfo {
 public:
  AudioStreamInfo(uint8_t bits, uint8_t channels, uint32_t rate) : bits_(bits), channels_(channels), rate_(rate) {}
  uint8_t get_bits_per_sample() const { return bits_; }
  uint8_t get_channels() const { return channels_; }
  uint32_t get_sample_rate() const { return rate_; }
 private:
  uint8_t bits_;
  uint8_t channels_;
  uint32_t rate_;
};
}
namespace setup_priority { static constexpr float AFTER_CONNECTION = 0.0f; }
class Component {
 public:
  virtual ~Component() = default;
  virtual void setup() {}
  virtual void loop() {}
  virtual void dump_config() {}
  virtual float get_setup_priority() const { return 0.0f; }
  void mark_failed() {}
  void cancel_timeout(const std::string &) {}
  template<typename F> void set_timeout(const std::string &, uint32_t, F &&) {}
};
template<typename... Ts> class Trigger {
 public:
  virtual ~Trigger() = default;
  void trigger(Ts...) {}
};
template<typename... Ts> class Action {
 public:
  virtual ~Action() = default;
  virtual void play(const Ts &...) = 0;
};
template<typename... Ts> class Condition {
 public:
  virtual ~Condition() = default;
  virtual bool check(const Ts &...) = 0;
};
namespace microphone {
struct AudioCapture { std::vector<uint8_t> data; };
class MicrophoneSource {
 public:
  template<typename F> void add_data_callback(F &&) {}
  void start() {}
  void stop() {}
};
}
namespace speaker {
class Speaker {
 public:
  virtual ~Speaker() = default;
  virtual size_t play(const uint8_t *data, size_t length, TickType_t) { return this->play(data, length); }
  virtual size_t play(const uint8_t *data, size_t length) = 0;
  virtual void start() = 0;
  virtual void stop() = 0;
  virtual bool is_stopped() const = 0;
  virtual void set_audio_stream_info(const audio::AudioStreamInfo &info) { info_ = info; }
  const audio::AudioStreamInfo &info() const { return info_; }
 private:
  audio::AudioStreamInfo info_{16, 1, 16000};
};
}
}

using esp_event_base_t = const char *;
using esp_websocket_client_handle_t = void *;
struct esp_websocket_client_config_t {
  const char *uri;
  int buffer_size;
  int task_stack;
  int reconnect_timeout_ms;
  int network_timeout_ms;
};
struct esp_websocket_event_data_t {
  int op_code;
  size_t payload_len;
  size_t data_len;
  size_t payload_offset;
  uint8_t *data_ptr;
};
static constexpr int WEBSOCKET_EVENT_ANY = 0;
static constexpr int WEBSOCKET_EVENT_CONNECTED = 1;
static constexpr int WEBSOCKET_EVENT_DISCONNECTED = 2;
static constexpr int WEBSOCKET_EVENT_DATA = 3;
static constexpr int WEBSOCKET_EVENT_ERROR = 4;
static constexpr int WS_TRANSPORT_OPCODES_TEXT = 1;
static constexpr int WS_TRANSPORT_OPCODES_BINARY = 2;
using WebSocketEventHandler = void (*)(void *, esp_event_base_t, int32_t, void *);
inline esp_websocket_client_handle_t esp_websocket_client_init(const esp_websocket_client_config_t *) { return nullptr; }
inline int esp_websocket_register_events(esp_websocket_client_handle_t, int, WebSocketEventHandler, void *) { return 0; }
inline int esp_websocket_client_start(esp_websocket_client_handle_t) { return 0; }
inline int esp_websocket_client_stop(esp_websocket_client_handle_t) { return 0; }
inline int esp_websocket_client_destroy(esp_websocket_client_handle_t) { return 0; }
inline int esp_websocket_client_send_bin(esp_websocket_client_handle_t, const char *, int len, TickType_t) { return len; }
inline int esp_websocket_client_send_text(esp_websocket_client_handle_t, const char *, int len, TickType_t) { return len; }
#define MALLOC_CAP_SPIRAM 0
inline void *heap_caps_malloc(size_t, int) { return nullptr; }

#ifndef ESP_OK
#define ESP_OK 0
#endif
