import asyncio
import aiofiles
from datetime import datetime, timezone
import json
import logging
import os.path

import voluptuous as vol

from homeassistant.components.climate import ClimateEntity, PLATFORM_SCHEMA
from homeassistant.components.climate.const import (ClimateEntityFeature, HVACMode, HVAC_MODES, ATTR_HVAC_MODE)
from homeassistant.const import (
    CONF_NAME, STATE_ON, STATE_OFF, STATE_UNKNOWN, STATE_UNAVAILABLE, ATTR_TEMPERATURE,
    PRECISION_TENTHS, PRECISION_HALVES, PRECISION_WHOLE)
from typing import Any
from homeassistant.core import Event, callback
try:
    from homeassistant.core import EventStateChangedData
except ImportError:  # Home Assistant < 2024.5 (e.g. 2024.4.4)
    EventStateChangedData = Any  # type: ignore[misc, assignment]
from homeassistant.helpers.event import async_track_state_change_event
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.restore_state import RestoreEntity
from . import Helper, YAML_CLIMATE_CONTROLLERS_KEY
from .ir_decoder import HALF_DEGREE_PROTOCOLS
from .ir_profile import CONTROLLER as ZS06_CONTROLLER
from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import UnitOfTemperature
from .controller import get_controller
from .easyiot import (
    EASYIOT_CLIMATE_DEVICE_CODE,
    build_create_ac_command,
    build_feedback_enable_command,
    build_sync_state_command,
    normalize_kfid_hex,
    parse_response_frames,
)
from .ir_discovery import (
    CONTROLLER_TYPE_EASYIOT,
    normalize_base_topic,
    publish_topic,
)
from homeassistant.components import mqtt
from homeassistant.components.mqtt import async_subscribe

_LOGGER = logging.getLogger(__name__)

DEFAULT_NAME = "SmartIR Climate"
DEFAULT_DELAY = 0.5

CONF_UNIQUE_ID = 'unique_id'
CONF_MODEL = 'model'
CONF_DEVICE_CODE = 'device_code'
CONF_CONTROLLER_DATA = "controller_data"
CONF_DELAY = "delay"
CONF_MQTT = "mqtt"
CONF_TEMPERATURE_SENSOR = 'temperature_sensor'
CONF_HUMIDITY_SENSOR = 'humidity_sensor'
CONF_POWER_SENSOR = 'power_sensor'
CONF_POWER_SENSOR_RESTORE_STATE = 'power_sensor_restore_state'

#them
switch = ["on", "off"]
mode = ["auto", "cool", "dry", "fan_only", "heat"]
temperature = [str(temp) for temp in range(16, 31)]  # Generating temperature values from 16 to 31
speed = ["auto", "low", "mid", "high"]

# them
EASYIOT_CONTROLLER = "Easyiot"

SUPPORT_FLAGS = (
    ClimateEntityFeature.TURN_OFF |
    ClimateEntityFeature.TURN_ON |
    ClimateEntityFeature.TARGET_TEMPERATURE | 
    ClimateEntityFeature.FAN_MODE
)

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend({
    vol.Optional(CONF_UNIQUE_ID): cv.string,
    vol.Optional(CONF_MODEL): cv.string,
    vol.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
    vol.Required(CONF_DEVICE_CODE): cv.positive_int,
    vol.Required(CONF_CONTROLLER_DATA): cv.string,
    vol.Optional(CONF_DELAY, default=DEFAULT_DELAY): cv.positive_float,
    vol.Optional(CONF_TEMPERATURE_SENSOR): cv.entity_id,
    vol.Optional(CONF_HUMIDITY_SENSOR): cv.entity_id,
    vol.Optional(CONF_POWER_SENSOR): cv.entity_id,
    vol.Optional(CONF_MQTT, default=False): cv.boolean,
    vol.Optional(CONF_POWER_SENSOR_RESTORE_STATE, default=False): cv.boolean
})

async def set_controller(self):
    """Set controller with given device code and feedback mode."""
    try:
        wait_for_mqtt = getattr(mqtt, "async_wait_for_mqtt_client", None)
        if callable(wait_for_mqtt):
            if not await wait_for_mqtt(self.hass):
                _LOGGER.warning(
                    "MQTT client is not ready yet; skipping Easyiot controller init for %s",
                    self._publish_topic,
                )
                return
        command_list = []
        if self._model:
            command_list.append({"send_command": build_create_ac_command(self._model)})
        command_list.append({"send_command": build_feedback_enable_command(self._feedback)})

        for command in command_list:
            await mqtt.async_publish(
                self.hass,
                self._publish_topic,
                json.dumps(command),
                qos=0,
                retain=False,
            )
            if self._delay > 0:
                await asyncio.sleep(self._delay)
    except Exception as e:
        _LOGGER.error(f"Error setting controller: {e}")


async def set_feedback(self, power=None, mode=None, temp=None, fan=None):
    """Set feedback based on power, mode, temperature, and fan speed."""
    try:
        command_list = []
        if power is not None:
            command_list.append({"send_command": build_sync_state_command(0x00, int(power, 16))})
        if mode is not None:
            command_list.append({"send_command": build_sync_state_command(0x01, int(mode, 16))})
        if temp is not None:
            command_list.append({"send_command": build_sync_state_command(0x02, int(temp, 16))})
        if fan is not None:
            command_list.append({"send_command": build_sync_state_command(0x04, int(fan, 16))})

        for command in command_list:
            await mqtt.async_publish(
                self.hass,
                self._publish_topic,
                json.dumps(command),
                qos=0,
                retain=False,
            )
            if self._delay > 0:
                await asyncio.sleep(self._delay)
    except Exception as e:
        _LOGGER.error(f"Error setting feedback: {e}")


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    """Set up the IR Climate platform."""
    _LOGGER.debug("Setting up the smartir platform")

    device_data = await Helper.load_device_json(
        hass, "climate", config.get(CONF_DEVICE_CODE)
    )
    if device_data is None:
        return

    yaml_config = {**config, "_from_yaml": True}
    async_add_entities([SmartIRClimate(
        hass, yaml_config, device_data
    )])


async def async_setup_entry(hass, entry, async_add_entities):
    config = {**entry.data, **entry.options}
    stored = hass.data["smartir"][entry.entry_id]
    if isinstance(stored, dict) and stored.get("controller_type") == CONTROLLER_TYPE_EASYIOT:
        entity_cfg = {
            CONF_DELAY: DEFAULT_DELAY,
            CONF_MQTT: False,
            **config,
            CONF_UNIQUE_ID: entry.entry_id,
            CONF_DEVICE_CODE: config.get(CONF_DEVICE_CODE, EASYIOT_CLIMATE_DEVICE_CODE),
            "rx_profile": None,
        }
        async_add_entities([SmartIRClimate(hass, entity_cfg, stored["data"])])
        return
    config = {CONF_DELAY: DEFAULT_DELAY, CONF_MQTT: False, **config,
              CONF_UNIQUE_ID: entry.entry_id, "rx_profile": stored}
    async_add_entities([SmartIRClimate(hass, config, stored["data"])])


class SmartIRClimate(ClimateEntity, RestoreEntity):
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, hass, config, device_data):
        _LOGGER.debug(
            f"SmartIRClimate init started for device {config.get(CONF_NAME)} supported models {device_data['supportedModels']}")
        self.hass = hass
        self._rx_profile = config.get("rx_profile")
        self._from_yaml = bool(config.get("_from_yaml", False))
        self._registered_yaml_topic = None
        self._legacy_profile = bool(self._rx_profile and self._rx_profile.get("legacy"))
        if self._rx_profile:
            self._attr_should_poll = False
        self._feedback_mode = config.get("feedback_mode", "verified" if config.get("feedback") else "off")
        self._feedback = self._feedback_mode != "off"
        self._guard = config.get("tx_guard", 2.0)
        self._stop_wait = config.get("stop_wait", 0.5)
        self._rearm_delay = config.get("rearm_delay", 0.0)
        self._converter_auto_rearm = bool(config.get("converter_auto_rearm", False))
        self._state_source = "initial"
        self._last_rx = None
        self._last_1692_probe = None
        self._last_feedback = None
        self._unique_id = config.get(CONF_UNIQUE_ID)
        self._model = config.get(CONF_MODEL)
        self._name = config.get(CONF_NAME)
        self._device_code = config.get(CONF_DEVICE_CODE)
        self._controller_data = config.get(CONF_CONTROLLER_DATA)
        if isinstance(self._controller_data, str) and self._controller_data.endswith("/set"):
            self._topic = self._controller_data[:-4]
            self._publish_topic = self._controller_data
        elif isinstance(self._controller_data, str):
            self._topic = self._controller_data
            self._publish_topic = publish_topic(self._controller_data) if self._controller_data else ""
        else:
            self._topic = self._controller_data
            self._publish_topic = self._controller_data
        self._delay = config.get(CONF_DELAY)
        self._mqtt = config.get(CONF_MQTT)
        self._temperature_sensor = config.get(CONF_TEMPERATURE_SENSOR)
        self._humidity_sensor = config.get(CONF_HUMIDITY_SENSOR)
        self._power_sensor = config.get(CONF_POWER_SENSOR)
        self._power_sensor_restore_state = config.get(CONF_POWER_SENSOR_RESTORE_STATE)
        self._manufacturer = config.get("manufacturer") or device_data['manufacturer']
        self._supported_models = device_data['supportedModels']
        if self._rx_profile:
            self._supported_controller = ZS06_CONTROLLER
        elif(self._mqtt == True):
            self._supported_controller = "MQTT"
        else:
            self._supported_controller = device_data['supportedController']
        if self._supported_controller == EASYIOT_CONTROLLER:
            if "feedback_mode" not in config and "feedback" not in config:
                self._feedback_mode = "native"
                self._feedback = True
            elif "feedback_mode" in config:
                self._feedback_mode = config["feedback_mode"]
                self._feedback = self._feedback_mode != "off"
            if self._model:
                self._model = normalize_kfid_hex(str(self._model))
        self._commands_encoding = "RawTimings" if self._rx_profile else device_data['commandsEncoding']
        self._min_temperature = device_data['minTemperature']
        self._max_temperature = device_data['maxTemperature']
        self._precision = device_data['precision'] 

        valid_hvac_modes = [x for x in device_data['operationModes'] if x in HVAC_MODES and
                            (not self._legacy_profile or any(ref["state"].get("mode") == x
                                                            for ref in self._rx_profile["candidate_references"]))]

        self._operation_modes = [HVACMode.OFF] + valid_hvac_modes
        self._fan_modes = device_data['fanModes']
        self._swing_modes = device_data.get('swingModes')
        self._commands = device_data['commands']

        self._rx_fan_modes = None
        self._rx_swing_modes = None
        if self._rx_profile:
            all_fans = []
            seen_fans = set()
            all_swings = []
            seen_swings = set()
            for mode_name in valid_hvac_modes:
                for fan_name in self._fans_for(mode_name):
                    if fan_name not in seen_fans:
                        seen_fans.add(fan_name)
                        all_fans.append(fan_name)
                    for swing_name in self._swing_modes_for(mode_name, fan_name):
                        if swing_name not in seen_swings:
                            seen_swings.add(swing_name)
                            all_swings.append(swing_name)
            self._rx_fan_modes = (
                [f for f in self._fan_modes if f in seen_fans]
                + [f for f in all_fans if f not in self._fan_modes]
            ) or list(self._fan_modes)
            if self._swing_modes:
                self._rx_swing_modes = [s for s in self._swing_modes if s in seen_swings] + [
                    s for s in all_swings if s not in self._swing_modes
                ]
            else:
                self._rx_swing_modes = all_swings

        self._target_temperature = self._min_temperature
        self._hvac_mode = HVACMode.OFF
        self._current_fan_mode = (self._rx_fan_modes or self._fan_modes)[0]
        self._current_swing_mode = None
        self._last_on_operation = None

        self._current_temperature = None
        self._current_humidity = None

        self._unit = (UnitOfTemperature.CELSIUS if self._rx_profile
                      else hass.config.units.temperature_unit)

        # Supported features
        self._support_flags = SUPPORT_FLAGS
        self._support_swing = False
        if self._rx_profile and not self._rx_profile["tx_enabled"]:
            self._support_flags = ClimateEntityFeature(0)

        if self._swing_modes:
            self._support_flags = self._support_flags | ClimateEntityFeature.SWING_MODE
            self._current_swing_mode = self._swing_modes[0]
            self._support_swing = True

        self._temp_lock = asyncio.Lock()
        self._on_by_remote = False

        self._controller = None

    async def async_initialize_controller(self):
        # Init the IR/RF controller
        self._controller = get_controller(
            self.hass,
            self._supported_controller,
            self._commands_encoding,
            self._controller_data,
            self._delay)
        if self._supported_controller == ZS06_CONTROLLER:
            try:
                await self._controller.async_start(
                    self._rx_profile, self._apply_remote_state, feedback=self._feedback,
                    apply_matches=self._feedback_mode in ("verified", "protocol"),
                    apply_protocol=self._feedback_mode == "protocol",
                    guard=self._guard, stop_wait=self._stop_wait,
                    probe_apply=self._record_1692_probe,
                    rearm_delay=self._rearm_delay,
                    converter_auto_rearm=self._converter_auto_rearm,
                    state_changed=self.async_write_ha_state,
                    reset_learning_on_start=True)
            except BaseException:
                await self._controller.async_close()
                raise
            if self.entity_id:
                self.hass.data.setdefault("smartir_zs06_entities", {})[self.entity_id] = self._controller
        # If controller is EAYIOT, then
        if self._supported_controller == EASYIOT_CONTROLLER:
            await set_controller(self)
            if self._feedback:
                await self.async_subscribe_topics()

    async def async_subscribe_topics(self):
        """Subscribe to MQTT topics."""
        async def message_handler(msg):
            await self.async_received_message(msg)

        self.async_on_remove(await async_subscribe(
            self.hass, self._topic, message_handler
        ))

    async def async_received_message(self, msg):
        """Handle messages received on ZB-IR01 MQTT base topic."""
        if getattr(msg, "retain", False) or not self._feedback:
            return
        if msg.topic != self._topic or not msg.payload:
            return
        try:
            payload_dict = json.loads(msg.payload)
            if not isinstance(payload_dict, dict):
                return
            last_received_command = payload_dict.get("last_received_command")
            if not last_received_command:
                return

            ac_frames = [
                frame
                for frame in parse_response_frames(last_received_command)
                if frame["type"] == "ac_status"
            ]
            if not ac_frames:
                return
            parsed = ac_frames[-1]

            separated_list = [parsed["raw"][i:i + 2] for i in range(0, len(parsed["raw"]), 2)]
            switch_index = parsed["power_idx"]
            mode_index = parsed["mode_idx"]
            temperature_index = parsed["temp_idx"]
            speed_index = parsed["fan_idx"]
            power = md = temp = fan = None
            if 0 <= switch_index < len(switch):
                power = separated_list[1]
                if switch[switch_index].lower() == 'off':
                    self._hvac_mode = switch[switch_index]
            if 0 <= mode_index < len(mode):
                if power is not None and switch[switch_index].lower() != 'off':
                    self._hvac_mode = mode[mode_index]
                    self._last_on_operation = mode[mode_index]
                    md = separated_list[2]
            if 0 <= temperature_index < len(temperature):
                if power is not None and switch[switch_index].lower() != 'off':
                    self._target_temperature = round(float(temperature[temperature_index]))
                    temp = separated_list[3]
            if 0 <= speed_index < len(speed):
                if power is not None and switch[switch_index].lower() != 'off':
                    self._current_fan_mode = speed[speed_index]
                    fan = separated_list[4]
            self._state_source = "remote_rx"
            self._last_rx = datetime.now(timezone.utc).isoformat()
            self.async_write_ha_state()
            await set_feedback(self, power, md, temp, fan)

        except (json.JSONDecodeError, TypeError, ValueError):
            _LOGGER.warning("Invalid JSON payload received: %s", msg.payload)

    async def async_added_to_hass(self):
        """Run when entity about to be added."""
        await super().async_added_to_hass()
        _LOGGER.debug(f"async_added_to_hass {self} {self.name} {self.supported_features}")

        last_state = await self.async_get_last_state()

        if last_state is not None:
            if last_state.state in self._operation_modes:
                self._hvac_mode = last_state.state
            self._state_source = 'restored'
            restored_fan = last_state.attributes.get('fan_mode')
            if restored_fan is not None:
                self._current_fan_mode = restored_fan
            self._current_swing_mode = last_state.attributes.get('swing_mode')
            restored_temp = last_state.attributes.get('temperature')
            if restored_temp is None:
                restored_temp = last_state.attributes.get('last_target_temperature')
            if restored_temp is not None:
                self._target_temperature = restored_temp

            if 'last_on_operation' in last_state.attributes:
                self._last_on_operation = last_state.attributes['last_on_operation']

        if self._rx_profile:
            active_mode = (
                self._hvac_mode if self._hvac_mode != HVACMode.OFF
                else self._last_on_operation or (self._operation_modes[1] if len(self._operation_modes) > 1 else None)
            )
            valid_fans = self._fans_for(active_mode) if active_mode else self.fan_modes
            if valid_fans and self._current_fan_mode not in valid_fans:
                self._current_fan_mode = valid_fans[0]

        if self._temperature_sensor:
            self.async_on_remove(async_track_state_change_event(self.hass, self._temperature_sensor,
                                           self._async_temp_sensor_changed))

            temp_sensor_state = self.hass.states.get(self._temperature_sensor)
            if temp_sensor_state and temp_sensor_state.state != STATE_UNKNOWN:
                self._async_update_temp(temp_sensor_state)

        if self._humidity_sensor:
            self.async_on_remove(async_track_state_change_event(self.hass, self._humidity_sensor,
                                           self._async_humidity_sensor_changed))

            humidity_sensor_state = self.hass.states.get(self._humidity_sensor)
            if humidity_sensor_state and humidity_sensor_state.state != STATE_UNKNOWN:
                self._async_update_humidity(humidity_sensor_state)

        if self._power_sensor:
            self.async_on_remove(async_track_state_change_event(self.hass, self._power_sensor,
                                           self._async_power_sensor_changed))

        await self.async_initialize_controller()

        if self._from_yaml and isinstance(self._controller_data, str):
            try:
                yaml_topic = normalize_base_topic(self._controller_data)
            except ValueError:
                yaml_topic = None
            if yaml_topic:
                self._registered_yaml_topic = yaml_topic
                self.hass.data.setdefault(YAML_CLIMATE_CONTROLLERS_KEY, {}).setdefault(
                    yaml_topic, {}
                )[id(self)] = self

    async def async_will_remove_from_hass(self):
        if self._registered_yaml_topic:
            yaml_map = self.hass.data.get(YAML_CLIMATE_CONTROLLERS_KEY)
            if isinstance(yaml_map, dict):
                holders = yaml_map.get(self._registered_yaml_topic)
                if isinstance(holders, dict):
                    holders.pop(id(self), None)
                    if not holders:
                        yaml_map.pop(self._registered_yaml_topic, None)
            self._registered_yaml_topic = None
        if self._rx_profile and self._controller is not None:
            entities = self.hass.data.get("smartir_zs06_entities", {})
            if self.entity_id and entities.get(self.entity_id) is self._controller:
                del entities[self.entity_id]
            await self._controller.async_close()
        await super().async_will_remove_from_hass()

    @callback
    def _apply_remote_state(self, state, received_at, source="verified", meta=None):
        """Apply inferred state directly. Never route RX through a TX setter."""
        if state.get("power") == "off":
            self._hvac_mode = HVACMode.OFF
        else:
            mode = state.get("mode")
            if mode is not None:
                self._hvac_mode = mode
                self._last_on_operation = mode
            fans = self._fans_for(self._hvac_mode) if self._rx_profile and self._hvac_mode != HVACMode.OFF else None
            if state.get("fan") is not None:
                if fans is None or not fans or state["fan"] in fans:
                    self._current_fan_mode = state["fan"]
                else:
                    self._current_fan_mode = fans[0]
            elif fans and self._current_fan_mode not in fans:
                self._current_fan_mode = fans[0]
            swings = (
                self._swing_modes_for(self._hvac_mode, self._current_fan_mode)
                if self._rx_profile and self._hvac_mode != HVACMode.OFF else None
            )
            if state.get("swing") is not None:
                if swings is None or state["swing"] in swings:
                    self._current_swing_mode = state["swing"]
            elif swings is not None and self._current_swing_mode not in swings:
                self._current_swing_mode = swings[0] if swings else None
            if state.get("temperature") is not None:
                self._target_temperature = state["temperature"]
        self._state_source = "remote_rx"
        self._last_rx = received_at
        feedback = {"status": "matched", "source": source,
                    "device_code": self._device_code, "state": state,
                    "nearest": [], "received_at": received_at}
        if meta:
            if meta.get("protocol"):
                feedback["protocol"] = meta["protocol"]
            if meta.get("raw_temperature") is not None:
                feedback["raw_temperature"] = meta["raw_temperature"]
        self._last_feedback = feedback
        self.async_write_ha_state()

    @callback
    def _record_1692_probe(self, result, received_at):
        """Expose TX-derived similarity without asserting or applying remote state."""
        nearest = result["candidates"][:2]
        self._last_1692_probe = {
            "status": result["status"],
            "state": result["state"],
            "nearest_unverified": [
                {"state": candidate["state"], "worst": round(candidate["worst"], 3),
                 "failed_pulses": candidate["failed_pulses"]} for candidate in nearest],
            "received_at": received_at,
        }
        self._last_feedback = {"status": result["status"], "source": result.get("source", "candidate"),
                               "device_code": self._device_code,
                               "state": result["state"], "nearest": self._last_1692_probe["nearest_unverified"],
                               "received_at": received_at}
        if result.get("protocol"):
            self._last_feedback["protocol"] = result["protocol"]
        self.async_write_ha_state()

    def _require_tx(self):
        if self._rx_profile and not self._rx_profile["tx_enabled"]:
            raise HomeAssistantError("This profile is RX-only; independent TX templates are required")

    def _swing_modes_for(self, mode, fan):
        mode_branch = self._commands.get(mode)
        if not isinstance(mode_branch, dict):
            return []
        branch = mode_branch.get(fan)
        if not isinstance(branch, dict):
            return []
        return list(branch) if branch and all(isinstance(value, dict) for value in branch.values()) else []

    def _fans_for(self, mode):
        mode_branch = self._commands.get(mode)
        if not isinstance(mode_branch, dict):
            return []
        if self._legacy_profile:
            usable = {ref["state"].get("fan") for ref in self._rx_profile["candidate_references"]
                      if ref["state"].get("mode") == mode}
            return [fan for fan in mode_branch if fan in usable]
        return list(mode_branch)

    def _resolve_tx_temperature(self, branch, temperature):
        key = format(temperature, "g")
        if key in branch:
            return temperature, key
        if not self._legacy_profile or self.target_temperature_step != PRECISION_HALVES:
            raise KeyError(key)
        available = []
        for candidate_key in branch:
            try:
                available.append((float(candidate_key), candidate_key))
            except (TypeError, ValueError):
                continue
        if not available:
            raise KeyError(key)
        available.sort(key=lambda item: item[0])
        if not available[0][0] <= temperature <= available[-1][0]:
            raise KeyError(key)
        if isinstance(self._target_temperature, (int, float)) and temperature > self._target_temperature:
            picked = next((item for item in available if item[0] >= temperature), available[-1])
        elif isinstance(self._target_temperature, (int, float)) and temperature < self._target_temperature:
            picked = next((item for item in reversed(available) if item[0] <= temperature), available[0])
        else:
            picked = min(available, key=lambda item: (abs(item[0] - temperature), item[0]))
        return picked

    def _resolve_state_command(self, mode, temperature, fan, swing=None):
        if mode == HVACMode.OFF:
            return temperature, self._commands["off"]
        branch = self._commands[mode][fan]
        if self._legacy_profile and self._swing_modes_for(mode, fan):
            branch = branch[swing]
        if mode == HVACMode.FAN_ONLY:
            if isinstance(branch, str):
                return temperature, branch
            if isinstance(branch, dict):
                key = format(temperature, "g")
                if key in branch:
                    return temperature, branch[key]
                first_cmd = next((val for val in branch.values() if isinstance(val, str)), None)
                if first_cmd is not None:
                    return temperature, first_cmd
        resolved_temp, key = self._resolve_tx_temperature(branch, temperature)
        return resolved_temp, branch[key]

    def _command_for_state(self, mode, temperature, fan, swing=None):
        return self._resolve_state_command(mode, temperature, fan, swing)[1]

    def _valid_swing(self, mode, fan, swing=None):
        swings = self._swing_modes_for(mode, fan)
        return (swing if swing in swings else (swings[0] if swings else None))

    async def _send_v2_state(self, mode, temperature, fan, swing=None):
        self._require_tx()
        try:
            if mode != HVACMode.OFF:
                swing = self._valid_swing(mode, fan, swing)
            tx_temp, command = self._resolve_state_command(mode, temperature, fan, swing)
        except (KeyError, TypeError, ValueError) as err:
            raise HomeAssistantError("No TX template for the requested state") from err
        state = ({"power": "off", "mode": None, "fan": None, "temperature": None}
                 if mode == HVACMode.OFF else
                 {"power": "on", "mode": mode, "fan": fan, "swing": swing,
                  "temperature": None if mode == HVACMode.FAN_ONLY else tx_temp})
        last_rx = self._last_rx
        await self._controller.send({"tx": command} if self._legacy_profile else command, state=state)
        if self._last_rx != last_rx:
            return  # A different remote state captured during guard takes precedence.
        # Optimistic after publish + experimental guard; never an AC acknowledgment.
        self._hvac_mode, self._target_temperature, self._current_fan_mode = mode, tx_temp, fan
        if mode != HVACMode.OFF:
            self._current_swing_mode = swing
            self._last_on_operation = mode
        self._state_source = "ha_tx_optimistic"
        self.async_write_ha_state()

    @property
    def unique_id(self):
        """Return a unique ID."""
        return self._unique_id

    @property
    def model(self):
        """Return a unique ID."""
        return self._model

    @property
    def name(self):
        """Return the name of the climate device."""
        return self._name

    @property
    def state(self):
        """Return the current state."""
        if self.hvac_mode != HVACMode.OFF:
            return self.hvac_mode
        return HVACMode.OFF

    @property
    def temperature_unit(self):
        """Return the unit of measurement."""
        return self._unit

    @property
    def min_temp(self):
        """Return the polling state."""
        return self._min_temperature

    @property
    def max_temp(self):
        """Return the polling state."""
        return self._max_temperature

    @property
    def target_temperature(self):
        """Return the temperature we try to reach."""
        if self._rx_profile and self._hvac_mode == HVACMode.FAN_ONLY:
            return None
        return self._target_temperature

    @property
    def target_temperature_step(self):
        """Return the supported step of target temperature."""
        if self._precision == PRECISION_HALVES:
            return PRECISION_HALVES
        if (self._legacy_profile and self._feedback_mode == "protocol"
                and ((self._rx_profile.get("protocols", frozenset()) & HALF_DEGREE_PROTOCOLS)
                     or (self._rx_profile.get("auto_decoder") or {}).get("summary", {}).get("half_degree"))):
            return PRECISION_HALVES
        if isinstance(self._target_temperature, (int, float)) and self._target_temperature % 1 != 0:
            return PRECISION_HALVES
        return self._precision

    @property
    def hvac_modes(self):
        """Return the list of available operation modes."""
        return self._operation_modes

    @property
    def hvac_mode(self):
        """Return hvac mode ie. heat, cool."""
        return self._hvac_mode

    @property
    def last_on_operation(self):
        """Return the last non-idle operation ie. heat, cool."""
        return self._last_on_operation

    @property
    def fan_modes(self):
        """Return a stable list of available fan modes across supported HVAC modes."""
        if self._rx_profile:
            return self._rx_fan_modes
        return self._fan_modes

    @property
    def fan_mode(self):
        """Return the fan setting."""
        return self._current_fan_mode

    @property
    def swing_modes(self):
        """Return a stable list of available swing modes across supported HVAC modes."""
        if self._rx_profile:
            return self._rx_swing_modes
        return self._swing_modes

    @property
    def swing_mode(self):
        """Return the current swing mode."""
        return self._current_swing_mode

    @property
    def current_temperature(self):
        """Return the current temperature."""
        return self._current_temperature

    @property
    def current_humidity(self):
        """Return the current humidity."""
        return self._current_humidity

    @property
    def supported_features(self):
        """Return the list of supported features."""
        return self._support_flags

    @property
    def extra_state_attributes(self):
        """Platform specific attributes."""
        return {
            **({'temperature': self._target_temperature, 'fan_mode': self._current_fan_mode}
               if self._rx_profile and not self._rx_profile['tx_enabled'] else {}),
            **({'state_source': self._state_source, 'last_remote_rx': self._last_rx,
                'smartir_feedback_mode': self._feedback_mode,
                'smartir_feedback_protocols': (
                    sorted(self._rx_profile.get('protocols', ()))
                    if self._rx_profile.get('protocols')
                    else (['Auto-Inferred'] if self._rx_profile.get('auto_decoder') else [])
                ),
                **({'smartir_auto_decoder': self._rx_profile['auto_decoder'].get('summary')}
                   if self._rx_profile.get('auto_decoder') else {}),
                'feedback_paused': bool(self._controller and getattr(self._controller, 'feedback_paused', False)),
                'feedback_pause_until': getattr(self._controller, 'pause_until', None),
                'feedback_pause_started_at': getattr(self._controller, 'pause_started_at', None),
                'feedback_pause_renewals': getattr(self._controller, 'pause_renewals', 0)}
               if self._rx_profile else {}),
            **({'smartir_1692_probe': self._last_1692_probe,
                'smartir_1692_invalid_codes': len(self._rx_profile['probe_invalid'])}
               if self._rx_profile and self._rx_profile.get('probe_references') else {}),
            **({'smartir_feedback': self._last_feedback,
                'smartir_feedback_invalid_commands': len(self._rx_profile.get('candidate_invalid', self._rx_profile.get('probe_invalid', ()))),
                'smartir_feedback_verified_states': len(self._rx_profile['references'])}
               if self._rx_profile and self._last_feedback else {}),
            **({'last_target_temperature': self._target_temperature}
               if self._rx_profile and self._hvac_mode == HVACMode.FAN_ONLY else {}),
            **({'controller_type': CONTROLLER_TYPE_EASYIOT,
                'model': self._model,
                'feedback_mode': self._feedback_mode,
                'state_source': self._state_source,
                'last_rx_at': self._last_rx}
               if self._supported_controller == EASYIOT_CONTROLLER else {}),
            'last_on_operation': self._last_on_operation,
            'device_code': self._device_code,
            'manufacturer': self._manufacturer,
            'supported_models': self._supported_models,
            'supported_controller': self._supported_controller,
            'commands_encoding': self._commands_encoding
        }

    async def async_set_temperature(self, **kwargs):
        """Set new target temperatures."""
        self._require_tx()
        if self._rx_profile:
            temperature = kwargs.get(ATTR_TEMPERATURE)
            if temperature is None:
                return
            mode = kwargs.get(ATTR_HVAC_MODE, self._hvac_mode)
            if mode == HVACMode.OFF:
                # Validate against the last-on matrix even when only adjusting the setpoint.
                last_mode = self._last_on_operation or self._operation_modes[1]
                fans = self._fans_for(last_mode)
                fan = self._current_fan_mode if self._current_fan_mode in fans else next(iter(fans), None)
                mode_branch = self._commands.get(last_mode)
                branch = mode_branch.get(fan, {}) if isinstance(mode_branch, dict) else {}
                if self._legacy_profile and self._swing_modes_for(last_mode, fan):
                    branch = branch.get(self._valid_swing(last_mode, fan, self._current_swing_mode), {})
                if last_mode == HVACMode.FAN_ONLY or not isinstance(branch, dict):
                    if not self._min_temperature <= temperature <= self._max_temperature:
                        raise HomeAssistantError("Unsupported setpoint")
                    resolved_temp = temperature
                else:
                    try:
                        resolved_temp, _ = self._resolve_tx_temperature(branch, temperature)
                    except KeyError as err:
                        raise HomeAssistantError("Unsupported setpoint") from err
                self._target_temperature = resolved_temp
                self.async_write_ha_state()
                return
            if mode == HVACMode.FAN_ONLY and self._hvac_mode == HVACMode.FAN_ONLY:
                if not self._min_temperature <= temperature <= self._max_temperature:
                    raise HomeAssistantError("Unsupported setpoint")
                self._target_temperature = temperature
                self.async_write_ha_state()
                return
            fans = self._fans_for(mode)
            fan = self._current_fan_mode if self._current_fan_mode in fans else next(iter(fans), None)
            await self._send_v2_state(mode, temperature, fan, self._current_swing_mode)
            return
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        temperature = kwargs.get(ATTR_TEMPERATURE)

        if temperature is None:
            return

        if temperature < self._min_temperature or temperature > self._max_temperature:
            _LOGGER.warning('The temperature value is out of min/max range')
            return

        if self._precision == PRECISION_WHOLE:
            self._target_temperature = round(temperature)
        else:
            self._target_temperature = round(temperature, 1)

        if hvac_mode:
            await self.async_set_hvac_mode(hvac_mode)
            return

        if not self._hvac_mode.lower() == HVACMode.OFF:
            if self._supported_controller == EASYIOT_CONTROLLER:
                target_temperature = '{0:g}'.format(self._target_temperature)
                await self._controller.send(self._commands[target_temperature])
            else:
                await self.send_command()

        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode):
        """Set operation mode."""
        self._require_tx()
        if self._rx_profile:
            fan = self._current_fan_mode
            if hvac_mode != HVACMode.OFF and fan not in self._fans_for(hvac_mode):
                fan = self._fans_for(hvac_mode)[0]
            await self._send_v2_state(hvac_mode, self._target_temperature, fan, self._current_swing_mode)
            return
        last_state = self._hvac_mode
        self._hvac_mode = hvac_mode

        if not hvac_mode == HVACMode.OFF:
            self._last_on_operation = hvac_mode

        if self._supported_controller == EASYIOT_CONTROLLER:
            if self._hvac_mode.lower() == HVACMode.OFF:
                await self._controller.send(self._commands['off'])
                #thay
                self.async_write_ha_state()
                # await self.async_update_ha_state()
                return
            if last_state == HVACMode.OFF:
                await self._controller.send(self._commands['on'])
            await asyncio.sleep(self._delay*2)
            await self._controller.send(self._commands[self._hvac_mode.lower()])
        else:
            await self.send_command()

        self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode):
        """Set fan mode."""
        self._require_tx()
        if self._rx_profile:
            if fan_mode not in self.fan_modes:
                raise HomeAssistantError("Unsupported fan mode")
            if self._hvac_mode == HVACMode.OFF:
                self._current_fan_mode = fan_mode
                ref_mode = self._last_on_operation or (self._operation_modes[1] if len(self._operation_modes) > 1 else None)
                self._current_swing_mode = self._valid_swing(ref_mode, fan_mode, self._current_swing_mode)
                self.async_write_ha_state()
            else:
                mode_fans = self._fans_for(self._hvac_mode)
                if fan_mode not in mode_fans:
                    if mode_fans and self._current_fan_mode not in mode_fans:
                        self._current_fan_mode = mode_fans[0]
                        self.async_write_ha_state()
                    allowed = ", ".join(mode_fans) if mode_fans else "none"
                    raise HomeAssistantError(
                        f"Fan mode '{fan_mode}' is not supported in {self._hvac_mode} mode (supported: {allowed})"
                    )
                await self._send_v2_state(self._hvac_mode, self._target_temperature, fan_mode, self._current_swing_mode)
            return
        self._current_fan_mode = fan_mode

        if not self._hvac_mode.lower() == HVACMode.OFF:
            if self._supported_controller == EASYIOT_CONTROLLER:
                if self._current_fan_mode.lower() == 'auto':
                    await self._controller.send(self._commands['auto1'])
                else:
                    await self._controller.send(self._commands[self._current_fan_mode.lower()])
            else:
                await self.send_command()

        self.async_write_ha_state()

    async def async_set_swing_mode(self, swing_mode):
        """Set swing mode."""
        self._require_tx()
        if self._rx_profile:
            if swing_mode not in self.swing_modes:
                raise HomeAssistantError("Unsupported swing mode")
            if self._hvac_mode == HVACMode.OFF:
                self._current_swing_mode = swing_mode
                self.async_write_ha_state()
            else:
                mode_swings = self._swing_modes_for(self._hvac_mode, self._current_fan_mode)
                if swing_mode not in mode_swings:
                    allowed = ", ".join(mode_swings) if mode_swings else "none"
                    raise HomeAssistantError(
                        f"Swing mode '{swing_mode}' is not supported in {self._hvac_mode}/{self._current_fan_mode} (supported: {allowed})"
                    )
                await self._send_v2_state(self._hvac_mode, self._target_temperature,
                                          self._current_fan_mode, swing_mode)
            return
        self._current_swing_mode = swing_mode

        if not self._hvac_mode.lower() == HVACMode.OFF:
            if self._supported_controller == EASYIOT_CONTROLLER:
                if self._current_swing_mode.lower() == "auto":
                    await self._controller.send(self._commands['swing_auto'])
                elif self._current_swing_mode.lower() == "top":
                    await self._controller.send(self._commands['swing_top'])
                elif self._current_swing_mode.lower() == "high":
                    await self._controller.send(self._commands['swing_high'])
                elif self._current_swing_mode.lower() == "medium":
                    await self._controller.send(self._commands['swing_mid'])
                elif self._current_swing_mode.lower() == "low":
                    await self._controller.send(self._commands['swing_low'])
                elif self._current_swing_mode.lower() == "on":
                    await self._controller.send(self._commands['swing_on'])
                elif self._current_swing_mode.lower() == "off":
                    await self._controller.send(self._commands['swing_off'])
                else:
                    await self._controller.send(self._commands['swing_bottom'])
            else:
                await self.send_command()

        self.async_write_ha_state()

    async def async_turn_off(self):
        """Turn off."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_turn_on(self):
        """Turn on."""
        if self._last_on_operation is not None:
            await self.async_set_hvac_mode(self._last_on_operation)
        else:
            await self.async_set_hvac_mode(self._operation_modes[1])

    async def send_command(self):
        self._require_tx()
        async with self._temp_lock:
            try:
                self._on_by_remote = False
                operation_mode = self._hvac_mode
                fan_mode = self._current_fan_mode
                swing_mode = self._current_swing_mode
                target_temperature = '{0:g}'.format(self._target_temperature)

                if operation_mode.lower() == HVACMode.OFF:
                    await self._controller.send(self._commands['off'])
                    return

                if 'on' in self._commands:
                    await self._controller.send(self._commands['on'])
                    await asyncio.sleep(self._delay)

                if self._support_swing == True:
                    await self._controller.send(
                        self._commands[operation_mode][fan_mode][swing_mode][target_temperature])
                else:
                    await self._controller.send(
                        self._commands[operation_mode][fan_mode][target_temperature])

            except Exception as e:
                _LOGGER.exception(e)

    @callback
    def _async_temp_sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        """Handle temperature sensor changes."""
        new_state = event.data["new_state"]   
        if new_state is None:
            return

        self._async_update_temp(new_state)

        self.async_write_ha_state()

    @callback
    def _async_humidity_sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        """Handle humidity sensor changes."""
        new_state = event.data["new_state"]
        if new_state is None:
            return

        self._async_update_humidity(new_state)

        self.async_write_ha_state()

    @callback
    def _async_power_sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        """Handle power sensor changes."""
        entity_id = event.data["entity_id"]
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]

        if new_state is None:
            return

        if old_state is not None and new_state.state == old_state.state:
            return

        if new_state.state == STATE_ON and self._hvac_mode == HVACMode.OFF:
            self._on_by_remote = True
            if self._power_sensor_restore_state == True and self._last_on_operation is not None:
                self._hvac_mode = self._last_on_operation
            else:
                self._hvac_mode = STATE_ON

            self.async_write_ha_state()

        if new_state.state == STATE_OFF:
            self._on_by_remote = False
            if self._hvac_mode != HVACMode.OFF:
                self._hvac_mode = HVACMode.OFF

            self.async_write_ha_state()

    @callback
    def _async_update_temp(self, state):
        """Update thermostat with latest state from temperature sensor."""
        try:
            if state.state != STATE_UNKNOWN and state.state != STATE_UNAVAILABLE:
                self._current_temperature = float(state.state)
        except ValueError as ex:
            _LOGGER.error("Unable to update from temperature sensor: %s", ex)

    @callback
    def _async_update_humidity(self, state):
        """Update thermostat with latest state from humidity sensor."""
        try:
            if state.state != STATE_UNKNOWN and state.state != STATE_UNAVAILABLE:
                self._current_humidity = float(state.state)
        except ValueError as ex:
            _LOGGER.error("Unable to update from humidity sensor: %s", ex)
