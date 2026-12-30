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
  void set_head(size_t value) { this->audio_head_ = value; }
  size_t head() const { return this->audio_head_; }
  size_t fill() const { return this->audio_fill_; }
  uint32_t first_byte_ms() const { return this->playback_first_byte_ms_; }
  uint32_t rate() const { return this->playback_sample_rate_; }
  using VaBridge::drain_audio_;
  using VaBridge::flush_playback_;
  using VaBridge::handle_text_message_;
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

int main() {
  try {
    test_json_control_parsing();
    test_stopped_speaker_retries();
    test_session_start_does_not_restart();
    test_flush_waits_for_next_audio();
    test_requeue_wraps_without_loss();
    test_first_byte_deadline_is_stable();
    std::cout << "va_bridge host tests passed (JSON, retry, session_start, flush, wrap, prebuffer)\n";
    return 0;
  } catch (const std::exception &err) {
    std::cerr << "FAIL: " << err.what() << '\n';
    return 1;
  }
}
