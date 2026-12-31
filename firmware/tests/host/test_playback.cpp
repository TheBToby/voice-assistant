#include "va_bridge.cpp"
#include <iostream>
#include <stdexcept>
#include <vector>

using esphome::va_bridge::VaBridge;
using esphome::va_bridge::parse_string_after_key;
using esphome::va_bridge::parse_uint_after_key;

class FakeSpeaker final : public esphome::speaker::Speaker {
 public:
  size_t play(const uint8_t *data, size_t length) override {
    return this->play(data, length, 0);
  }
  size_t play(const uint8_t *data, size_t length, TickType_t ticks) override {
    play_calls++;
    last_ticks = ticks;
    if (stopped) this->start();
    if (play_calls <= zero_accept_calls) return 0;
    size_t accepted = std::min(length, accept_length);
    played.insert(played.end(), data, data + accepted);
    return accepted;
  }
  void start() override { start_calls++; stopped = false; }
  void stop() override { stop_calls++; stopped = true; }
  bool is_stopped() const override { return stopped; }

  bool stopped{true};
  int start_calls{0};
  int stop_calls{0};
  int play_calls{0};
  int zero_accept_calls{0};
  size_t accept_length{1024};
  TickType_t last_ticks{0};
  std::vector<uint8_t> played;
};

class TestBridge final : public VaBridge {
 public:
  TestBridge() {
    this->audio_buf_ = new uint8_t[kAudioBufBytes]();
    this->playback_started_ = true;
    this->playback_first_byte_ms_ = 1;
  }
  ~TestBridge() { delete[] this->audio_buf_; }
  void use_speaker(FakeSpeaker *speaker) { this->speaker_ = speaker; }
  void set_streaming(bool value) { this->streaming_ = value; }
  void set_start_pending(bool value) { this->start_pending_ = value; }
  void set_ws_connected(bool value) { this->ws_connected_ = value; }
  void set_ws_handle(void *handle) { this->ws_handle_ = handle; }
  void *ws_handle() const { return this->ws_handle_; }
  void set_head(size_t value) { this->audio_head_ = value; }
  size_t head() const { return this->audio_head_; }
  size_t fill() const { return this->audio_fill_; }
  uint32_t first_byte_ms() const { return this->playback_first_byte_ms_; }
  uint32_t rate() const { return this->playback_sample_rate_; }
  using VaBridge::drain_audio_;
  using VaBridge::flush_playback_;
  using VaBridge::handle_text_message_;
  using VaBridge::connect_;
  void push(const std::vector<uint8_t> &data) {
    this->ring_push_(this->audio_buf_, kAudioBufBytes, &this->audio_head_, &this->audio_fill_,
                     &this->audio_mux_, data.data(), data.size());
  }
  std::vector<uint8_t> pop_all() {
    std::vector<uint8_t> out(this->audio_fill_);
    size_t len = this->ring_pop_(this->audio_buf_, kAudioBufBytes, &this->audio_head_,
                                 &this->audio_fill_, &this->audio_mux_, out.data(), out.size());
    out.resize(len);
    return out;
  }
  using VaBridge::kAudioBufBytes;
};

static void require(bool condition, const char *message) {
  if (!condition) throw std::runtime_error(message);
}

static std::vector<uint8_t> pattern(size_t size, uint8_t seed = 0) {
  std::vector<uint8_t> data(size);
  for (size_t i = 0; i < size; i++) data[i] = static_cast<uint8_t>(seed + i * 37U);
  return data;
}

static void test_json_control_parsing() {
  std::string value;
  uint32_t number = 0;
  require(parse_string_after_key(R"({"type":"phase","phase":"thinking"})", "\"type\"", value) && value == "phase",
          "compact JSON type parsing failed");
  require(parse_string_after_key(R"({"type": "phase", "phase": "thinking"})", "\"phase\"", value) && value == "thinking",
          "spaced JSON key parsing matched a value instead of the key");
  require(parse_uint_after_key(R"({"type" : "session_start", "tts_sample_rate" : 24000})",
                               "\"tts_sample_rate\"", number) && number == 24000,
          "numeric JSON parsing failed");
  require(!parse_string_after_key(R"({"type" "phase"})", "\"type\"", value),
          "invalid JSON was accepted");
}

static void test_stopped_speaker_retries() {
  TestBridge bridge;
  FakeSpeaker speaker;
  bridge.use_speaker(&speaker);
  auto data = pattern(1024);
  bridge.push(data);
  speaker.zero_accept_calls = 1;
  require(!bridge.drain_audio_(), "first drain should retry");
  require(speaker.play_calls == 1 && speaker.start_calls == 1, "stopped speaker was not started by play");
  require(speaker.last_ticks == 100, "play did not wait for asynchronous startup");
  require(bridge.fill() == data.size(), "unaccepted audio was dropped");
  require(bridge.drain_audio_(), "second drain should accept audio");
  require(speaker.played == data, "retry changed audio bytes");
  require(bridge.fill() == 0, "retry left queued bytes");
}

static void test_session_start_does_not_restart() {
  TestBridge bridge;
  FakeSpeaker speaker;
  speaker.stopped = false;
  bridge.use_speaker(&speaker);
  bridge.set_sample_rate(24000);
  bridge.handle_text_message_(R"({"type": "session_start", "tts_sample_rate": 24000})");
  require(speaker.start_calls == 0 && speaker.stop_calls == 0, "matching session_start restarted speaker");
  require(bridge.rate() == 24000, "matching session_start changed rate");
  bridge.set_streaming(true);
  bridge.handle_text_message_(R"({"type":"session_start","tts_sample_rate":16000})");
  require(speaker.stop_calls == 1 && speaker.start_calls == 0, "mismatch did not stop cleanly");
}

static void test_flush_waits_for_next_audio() {
  TestBridge bridge;
  FakeSpeaker speaker;
  speaker.stopped = false;
  bridge.use_speaker(&speaker);
  bridge.flush_playback_();
  require(speaker.stop_calls == 1 && speaker.start_calls == 0, "flush used racy stop/start");
}

static void test_requeue_wraps_without_loss() {
  TestBridge bridge;
  FakeSpeaker speaker;
  speaker.stopped = false;
  speaker.zero_accept_calls = 1;
  bridge.use_speaker(&speaker);
  bridge.set_head(TestBridge::kAudioBufBytes - 100);
  auto data = pattern(1024, 11);
  bridge.push(data);
  require(!bridge.drain_audio_(), "wrap drain should retry");
  require(bridge.fill() == data.size(), "wrap requeue lost bytes");
  require(bridge.head() == TestBridge::kAudioBufBytes - 100, "wrap requeue head is wrong");
  auto queued = bridge.pop_all();
  require(queued == data, "wrap requeue corrupted byte order");
}

static void test_first_byte_deadline_is_stable() {
  TestBridge bridge;
  FakeSpeaker speaker;
  bridge.use_speaker(&speaker);
  bridge.flush_playback_();
  auto data = pattern(100);
  esp_websocket_event_data_t event{WS_TRANSPORT_OPCODES_BINARY, data.size(), data.size(), 0, data.data()};
  fake_millis = 1000;
  bridge.on_ws_event(WEBSOCKET_EVENT_DATA, &event);
  fake_millis = 1300;
  bridge.on_ws_event(WEBSOCKET_EVENT_DATA, &event);
  require(bridge.first_byte_ms() == 1000, "later chunks reset prebuffer deadline");
}

static void test_disconnect_defers_cleanup_and_retries_pending() {
  fake_reset_scheduler();
  fake_reset_ws();
  TestBridge bridge;
  bridge.set_ws_handle(reinterpret_cast<void *>(0x1));
  bridge.set_start_pending(true);
  esp_websocket_event_data_t event{};
  event.client = reinterpret_cast<esp_websocket_client_handle_t>(0x1);
  fake_ws_event_active = true;
  bridge.on_ws_event(WEBSOCKET_EVENT_DISCONNECTED, &event);
  fake_ws_event_active = false;
  require(fake_ws_cleanup_violations == 0, "disconnect cleaned up the client inside its event callback");
  require(fake_ws_stop_calls == 0 && fake_ws_destroy_calls == 0, "disconnect did not defer client cleanup");
  require(fake_deferred_callbacks.size() == 1, "disconnect did not queue exactly one cleanup");
  require(fake_has_timeout("va_bridge_reconnect"), "initial pending connection was not retried");
  require(bridge.is_session_active(), "pending session was cancelled by a retryable disconnect");
  fake_run_deferred();
  require(fake_ws_stop_calls == 1 && fake_ws_destroy_calls == 1, "deferred disconnect cleanup did not run");
  require(fake_ws_cleanup_violations == 0, "deferred cleanup ran in the websocket callback context");
  require(fake_has_timeout("va_bridge_reconnect"), "deferred cleanup cancelled the pending reconnect");
}

static void test_end_message_defers_cleanup() {
  fake_reset_scheduler();
  fake_reset_ws();
  TestBridge bridge;
  bridge.set_ws_handle(reinterpret_cast<void *>(0x1));
  bridge.set_streaming(true);
  std::string message = R"({"type":"end","reason":"done"})";
  esp_websocket_event_data_t event{WS_TRANSPORT_OPCODES_TEXT, message.size(), message.size(), 0,
                                   reinterpret_cast<uint8_t *>(message.data())};
  event.client = reinterpret_cast<esp_websocket_client_handle_t>(0x1);
  fake_ws_event_active = true;
  bridge.on_ws_event(WEBSOCKET_EVENT_DATA, &event);
  fake_ws_event_active = false;
  require(fake_ws_cleanup_violations == 0, "end message stopped the client inside its event callback");
  require(fake_ws_stop_calls == 0 && fake_ws_destroy_calls == 0, "end message did not defer client cleanup");
  require(!bridge.is_streaming(), "end message left streaming active");
  require(fake_deferred_callbacks.size() == 1, "end message did not queue exactly one cleanup");
  require(!fake_has_timeout("va_bridge_reconnect"), "end message scheduled an unwanted reconnect");
  fake_run_deferred();
  require(fake_ws_stop_calls == 1 && fake_ws_destroy_calls == 1, "deferred end cleanup did not run");
  require(fake_ws_cleanup_violations == 0, "deferred end cleanup ran in the websocket callback context");
}

static void test_stale_disconnect_is_ignored() {
  fake_reset_scheduler();
  fake_reset_ws();
  TestBridge bridge;
  auto *current_client = reinterpret_cast<void *>(0x2);
  bridge.set_ws_handle(current_client);
  bridge.set_ws_connected(true);
  bridge.set_streaming(true);
  esp_websocket_event_data_t event{};
  event.client = reinterpret_cast<esp_websocket_client_handle_t>(0x1);
  bridge.on_ws_event(WEBSOCKET_EVENT_DISCONNECTED, &event);
  require(bridge.is_connected(), "stale client marked the current connection disconnected");
  require(bridge.ws_handle() == current_client, "stale client replaced the current handle");
  require(bridge.is_streaming(), "stale client stopped the current stream");
  require(fake_ws_stop_calls == 0 && fake_ws_destroy_calls == 0, "stale client cleaned up the current connection");
  require(fake_deferred_callbacks.empty(), "stale client queued cleanup for the current connection");
  require(!fake_has_timeout("va_bridge_reconnect"), "stale client scheduled an unwanted reconnect");
}

static void test_connect_uses_authorization_header() {
  fake_reset_scheduler();
  fake_reset_ws();
  TestBridge bridge;
  bridge.set_url("ws://bridge.local/api/ws");
  bridge.set_token("test-token");
  bridge.connect_();
  require(fake_ws_last_uri == "ws://bridge.local/api/ws", "websocket uri contains credentials or was changed");
  require(fake_ws_last_headers == "Authorization: Bearer test-token\r\n", "authorization header is missing or malformed");
}

static void test_connect_disables_internal_reconnect() {
  fake_reset_scheduler();
  fake_reset_ws();
  TestBridge bridge;
  bridge.connect_();
  require(fake_ws_last_config.disable_auto_reconnect, "internal websocket reconnect conflicts with bridge backoff");
  require(fake_ws_last_headers.empty(), "empty token produced an authorization header");
}

int main() {
  try {
    test_json_control_parsing();
    test_stopped_speaker_retries();
    test_session_start_does_not_restart();
    test_flush_waits_for_next_audio();
    test_requeue_wraps_without_loss();
    test_first_byte_deadline_is_stable();
    test_disconnect_defers_cleanup_and_retries_pending();
    test_end_message_defers_cleanup();
    test_stale_disconnect_is_ignored();
    test_connect_uses_authorization_header();
    test_connect_disables_internal_reconnect();
    std::cout << "va_bridge host tests passed (JSON, retry, session_start, flush, wrap, prebuffer, cleanup, reconnect, auth)\n";
    return 0;
  } catch (const std::exception &err) {
    std::cerr << "FAIL: " << err.what() << '\n';
    return 1;
  }
}
