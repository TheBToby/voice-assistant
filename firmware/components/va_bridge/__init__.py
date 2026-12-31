"""va_bridge — ESPHome external component: satellite link to the voice-assistant
bridge server over a single WebSocket connection per conversation.

Protocol (see server/app/protocol.py):
  uplink   binary frames: PCM16LE mono at the microphone source sample rate
           text  {"type": "hello", "follow_up_timeout_ms": N}  (once per session)
           text  {"type": "bye"}                                (local stop)
  downlink binary frames: TTS PCM16LE mono at the configured sample rate,
           which session_start verifies
           text  session_start / phase / barge_in / end / error

Authentication uses the Authorization: Bearer header, keeping the token out of
the WebSocket URL. No Home Assistant API dependency: this component is a plain
ESPHome component and talks only to the bridge URL.
"""

import esphome.codegen as cg
import esphome.config_validation as cv
from esphome import automation
from esphome.components import microphone, speaker
from esphome.const import CONF_ID, CONF_SAMPLE_RATE, CONF_TRIGGER_ID, CONF_URL

CODEOWNERS = ["@you"]
DEPENDENCIES = ["network", "microphone", "speaker"]

CONF_MICROPHONE = "microphone"
CONF_SPEAKER = "speaker"
CONF_TOKEN = "token"
CONF_BARGE_IN = "barge_in"
CONF_FOLLOW_UP_TIMEOUT_MS = "follow_up_timeout_ms"
CONF_ON_PHASE = "on_phase"
CONF_ON_END = "on_end"
CONF_ON_ERROR = "on_error"


def validate_websocket_url(value):
    value = cv.string_strict(value)
    if not value.startswith(("ws://", "wss://")):
        raise cv.Invalid("URL must start with ws:// or wss://")
    return value


va_bridge_ns = cg.esphome_ns.namespace("va_bridge")
VaBridge = va_bridge_ns.class_("VaBridge", cg.Component)
OnPhaseTrigger = va_bridge_ns.class_(
    "OnPhaseTrigger", automation.Trigger.template(cg.std_string)
)
OnEndTrigger = va_bridge_ns.class_(
    "OnEndTrigger", automation.Trigger.template(cg.std_string)
)
OnErrorTrigger = va_bridge_ns.class_(
    "OnErrorTrigger", automation.Trigger.template(cg.std_string)
)
StartAction = va_bridge_ns.class_("StartAction", automation.Action)
StopAction = va_bridge_ns.class_("StopAction", automation.Action)
ConnectedCondition = va_bridge_ns.class_("ConnectedCondition", automation.Condition)

CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(VaBridge),
            cv.Required(CONF_URL): validate_websocket_url,
            cv.Optional(CONF_TOKEN, default=""): cv.string,
            cv.Required(CONF_MICROPHONE): microphone.microphone_source_schema(
                min_bits_per_sample=16,
                max_bits_per_sample=16,
                min_channels=1,
                max_channels=1,
            ),
            cv.Required(CONF_SPEAKER): cv.use_id(speaker.Speaker),
            cv.Optional(CONF_BARGE_IN, default=False): cv.boolean,
            cv.Optional(CONF_SAMPLE_RATE, default=24000): cv.int_range(
                min=8000, max=48000
            ),
            cv.Optional(CONF_FOLLOW_UP_TIMEOUT_MS, default=8000): cv.int_range(
                min=0, max=60000
            ),
            cv.Optional(CONF_ON_PHASE): automation.validate_automation(
                {
                    cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(OnPhaseTrigger),
                }
            ),
            cv.Optional(CONF_ON_END): automation.validate_automation(
                {
                    cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(OnEndTrigger),
                }
            ),
            cv.Optional(CONF_ON_ERROR): automation.validate_automation(
                {
                    cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(OnErrorTrigger),
                }
            ),
        }
    ).extend(cv.COMPONENT_SCHEMA),
    cv.only_on_esp32,
    cv.only_with_framework("esp-idf"),
)


async def to_code(config):
    # esp_websocket_client is a managed IDF component since IDF 6.x (not a
    # builtin anymore); it links esp_tls even for plain ws:// connections.
    from esphome.components import esp32

    esp32.add_idf_component(name="espressif/esp_websocket_client", ref="1.9.0")
    esp32.request_tls()

    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    cg.add(var.set_url(config[CONF_URL]))
    cg.add(var.set_token(config[CONF_TOKEN]))
    cg.add(var.set_barge_in(config[CONF_BARGE_IN]))
    cg.add(var.set_sample_rate(config[CONF_SAMPLE_RATE]))
    cg.add(var.set_follow_up_timeout_ms(config[CONF_FOLLOW_UP_TIMEOUT_MS]))

    mic_source = await microphone.microphone_source_to_code(
        config[CONF_MICROPHONE], passive=False
    )
    cg.add(var.set_microphone_source(mic_source))

    spk = await cg.get_variable(config[CONF_SPEAKER])
    cg.add(var.set_speaker(spk))

    for conf in config.get(CONF_ON_PHASE, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.std_string, "phase")], conf)
    for conf in config.get(CONF_ON_END, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.std_string, "reason")], conf)
    for conf in config.get(CONF_ON_ERROR, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.std_string, "message")], conf)


VA_BRIDGE_ACTION_SCHEMA = cv.maybe_simple_value(
    cv.Schema({cv.GenerateID(): cv.use_id(VaBridge)}),
    key=CONF_ID,
)


@automation.register_action(
    "va_bridge.start", StartAction, VA_BRIDGE_ACTION_SCHEMA, synchronous=True
)
async def va_bridge_start_to_code(config, action_id, template_arg, args):
    parent = await cg.get_variable(config[CONF_ID])
    return cg.new_Pvariable(action_id, template_arg, parent)


@automation.register_action(
    "va_bridge.stop", StopAction, VA_BRIDGE_ACTION_SCHEMA, synchronous=True
)
async def va_bridge_stop_to_code(config, action_id, template_arg, args):
    parent = await cg.get_variable(config[CONF_ID])
    return cg.new_Pvariable(action_id, template_arg, parent)


@automation.register_condition(
    "va_bridge.connected", ConnectedCondition, VA_BRIDGE_ACTION_SCHEMA
)
async def va_bridge_connected_to_code(config, condition_id, template_arg, args):
    parent = await cg.get_variable(config[CONF_ID])
    return cg.new_Pvariable(condition_id, template_arg, parent)
