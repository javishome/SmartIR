import asyncio
import aiofiles
import json
import logging
import os.path

import voluptuous as vol

from homeassistant.components.climate import ClimateEntity, PLATFORM_SCHEMA
from homeassistant.components.climate.const import (ClimateEntityFeature, HVACMode, HVAC_MODES, ATTR_HVAC_MODE)
from homeassistant.const import (
    CONF_NAME, STATE_ON, STATE_OFF, STATE_UNKNOWN, STATE_UNAVAILABLE, ATTR_TEMPERATURE,
    PRECISION_TENTHS, PRECISION_HALVES, PRECISION_WHOLE)
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers.event import async_track_state_change_event
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.restore_state import RestoreEntity
from . import COMPONENT_ABS_DIR, Helper
from .ir_profile import CONTROLLER as ZS06_CONTROLLER
from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import UnitOfTemperature
from .controller import get_controller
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
    """Set controller with given device code."""
    
    def create_command(command_str):
        output = [int(command_str[i:i + 2], 16) for i in range(0, len(command_str), 2)]
        checksum = zigbeeUartFrameCalcXOR(output)
        command_str += f"{checksum:02x}"
        return {"send_command": command_str}

    def zigbeeUartFrameCalcXOR(msg):
        xor_result = 0
        for byte in msg:
            xor_result ^= byte
        return xor_result

    try:
        base_command = "8001" + self._model + "00"
        enable_feedback_command = "8201000000"
        command_list = [create_command(base_command), create_command(enable_feedback_command)]

        for command in command_list:
            service_data = {
                'topic': self._controller_data,
                'payload': json.dumps(command)
            }
            await self.hass.services.async_call('mqtt', 'publish', service_data)
            await asyncio.sleep(self._delay)
    except Exception as e:
        _LOGGER.error(f"Error setting controller: {e}")


async def set_feedback(self, power=None, mode=None, temp=None, fan=None):
    """Set feedback based on power, mode, temperature, and fan speed."""

    def create_command(prefix, value):
        command_str = f"8f01{prefix}{value}00"
        output = [int(command_str[i:i + 2], 16) for i in range(0, len(command_str), 2)]
        checksum = zigbeeUartFrameCalcXOR(output)
        command_str += f"{checksum:02x}"
        return {"send_command": command_str}

    def zigbeeUartFrameCalcXOR(msg):
        xor_result = 0
        for byte in msg:
            xor_result ^= byte
        return xor_result

    try:
        command_list = []
        if power is not None:
            command_list.append(create_command("00", power))
        if mode is not None:
            command_list.append(create_command("01", mode))
        if temp is not None:
            command_list.append(create_command("02", temp))
        if fan is not None:
            command_list.append(create_command("04", fan))

        for command in command_list:
            service_data = {
                'topic': self._controller_data,
                'payload': json.dumps(command)
            }
            await self.hass.services.async_call('mqtt', 'publish', service_data)
            await asyncio.sleep(self._delay)
    except Exception as e:
        _LOGGER.error(f"Error setting feedback: {e}")


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    """Set up the IR Climate platform."""
    _LOGGER.debug("Setting up the smartir platform")

    device_code = config.get(CONF_DEVICE_CODE)
    device_files_subdir = os.path.join('codes', 'climate')
    device_files_absdir = os.path.join(COMPONENT_ABS_DIR, device_files_subdir)

    if not os.path.isdir(device_files_absdir):
        os.makedirs(device_files_absdir)

    device_json_filename = str(device_code) + '.json'
    device_json_path = os.path.join(device_files_absdir, device_json_filename)

    if not os.path.exists(device_json_path):
        _LOGGER.warning("Couldn't find the device Json file. The component will " \
                        "try to download it from the GitHub repo.")

        try:
            codes_source = ("https://raw.githubusercontent.com/"
                            "javishome/SmartIR/master/"
                            "codes/climate/{}.json")

            await Helper.downloader(codes_source.format(device_code), device_json_path)
        except Exception:
            _LOGGER.error("There was an error while downloading the device Json file. " \
                          "Please check your internet connection or if the device code " \
                          "exists on GitHub. If the problem still exists please " \
                          "place the file manually in the proper directory.")
            return
        
    try:
        async with aiofiles.open(device_json_path, mode='r') as j:
            _LOGGER.debug(f"loading json file {device_json_path}")
            content = await j.read()
            device_data = json.loads(content)
            _LOGGER.debug(f"{device_json_path} file loaded")
    except Exception:
        _LOGGER.error("The device Json file is invalid")
        return

    async_add_entities([SmartIRClimate(
        hass, config, device_data
    )])


async def async_setup_entry(hass, entry, async_add_entities):
    config = {**entry.data, **entry.options}
    profile = hass.data["smartir"][entry.entry_id]
    config = {CONF_DELAY: DEFAULT_DELAY, CONF_MQTT: False, **config,
              CONF_UNIQUE_ID: entry.entry_id, "rx_profile": profile}
    async_add_entities([SmartIRClimate(hass, config, profile["data"])])


class SmartIRClimate(ClimateEntity, RestoreEntity):
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, hass, config, device_data):
        _LOGGER.debug(
            f"SmartIRClimate init started for device {config.get(CONF_NAME)} supported models {device_data['supportedModels']}")
        self.hass = hass
        self._rx_profile = config.get("rx_profile")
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
        self._topic = '/'.join(self._controller_data.split('/')[:-1])
        self._delay = config.get(CONF_DELAY)
        self._mqtt = config.get(CONF_MQTT)
        self._temperature_sensor = config.get(CONF_TEMPERATURE_SENSOR)
        self._humidity_sensor = config.get(CONF_HUMIDITY_SENSOR)
        self._power_sensor = config.get(CONF_POWER_SENSOR)
        self._power_sensor_restore_state = config.get(CONF_POWER_SENSOR_RESTORE_STATE)
        self._manufacturer = device_data['manufacturer']
        self._supported_models = device_data['supportedModels']
        if self._rx_profile:
            self._supported_controller = ZS06_CONTROLLER
        elif(self._mqtt == True):
            self._supported_controller = "MQTT"
        else:
            self._supported_controller = device_data['supportedController']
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

        self._target_temperature = self._min_temperature
        self._hvac_mode = HVACMode.OFF
        self._current_fan_mode = self._fan_modes[0]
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
                    apply_matches=self._feedback_mode == "verified",
                    guard=self._guard, stop_wait=self._stop_wait,
                    probe_apply=self._record_1692_probe,
                    rearm_delay=self._rearm_delay,
                    converter_auto_rearm=self._converter_auto_rearm)
            except BaseException:
                await self._controller.async_close()
                raise
        # If controller is EAYIOT, then
        if self._supported_controller == EASYIOT_CONTROLLER:
            await set_controller(self)
            await self.async_subscribe_topics()

    async def async_subscribe_topics(self):
        """Subscribe to MQTT topics."""
        async def message_handler(msg):
            await self.async_received_message(msg)

        self.async_on_remove(await async_subscribe(
            self.hass, self._topic, message_handler
        ))

    async def async_received_message(self, msg):
        """Handle messages received on zigbee2mqtt/0xf4b3b1fffe45fda8/set topic."""
        # Check if the message topic matches the expected topic
        if msg.topic != self._topic or not msg.payload:
            return
        try:
            payload_dict = json.loads(msg.payload)
            last_received_command = payload_dict.get("last_received_command")
            if not last_received_command:
                return

            separated_list = [last_received_command[i:i + 2] for i in range(0, len(last_received_command), 2)]
            if len(separated_list) >= 5 and separated_list[0] == "08":
                switch_index = int(separated_list[1], 16)
                mode_index = int(separated_list[2], 16)
                speed_index = int(separated_list[4], 16)
                temperature_index = int(separated_list[3], 16)
                power = md = temp = fan = None
                if 0 <= switch_index < len(switch):
                    power = separated_list[1]
                    if switch[switch_index].lower() == 'off':
                        self._hvac_mode = switch[switch_index]
                if 0 <= mode_index < len(mode):
                    if (power is not None):
                        if (switch[switch_index].lower() != 'off'):
                            self._hvac_mode = mode[mode_index]
                            self._last_on_operation = mode[mode_index]
                            md = separated_list[2]
                if 0 <= temperature_index < len(temperature):
                    if (power is not None):
                        if (switch[switch_index].lower() != 'off'):
                            self._target_temperature = round(float(temperature[temperature_index]))
                            temp = separated_list[3]
                if 0 <= speed_index < len(speed):
                    if (power is not None):
                        if (switch[switch_index].lower() != 'off'):
                            self._current_fan_mode = speed[speed_index]
                            fan = separated_list[4]
                # await self.async_update_ha_state()
                self.async_write_ha_state()
                await set_feedback(self, power, md, temp, fan)

        except json.JSONDecodeError:
            # Log the error as a warning or ignore the message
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
            self._current_fan_mode = last_state.attributes.get('fan_mode', self._current_fan_mode)
            self._current_swing_mode = last_state.attributes.get('swing_mode')
            self._target_temperature = last_state.attributes.get('temperature', self._target_temperature)

            if 'last_on_operation' in last_state.attributes:
                self._last_on_operation = last_state.attributes['last_on_operation']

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

    async def async_will_remove_from_hass(self):
        if self._rx_profile and self._controller is not None:
            await self._controller.async_close()
        await super().async_will_remove_from_hass()

    @callback
    def _apply_remote_state(self, state, received_at):
        """Apply inferred state directly. Never route RX through a TX setter."""
        if state["power"] == "off":
            self._hvac_mode = HVACMode.OFF
        else:
            self._hvac_mode = state["mode"]
            self._last_on_operation = state["mode"]
            if state.get("fan") is not None:
                self._current_fan_mode = state["fan"]
            if state.get("swing") is not None:
                self._current_swing_mode = state["swing"]
            if state["temperature"] is not None:
                self._target_temperature = state["temperature"]
        self._state_source = "remote_rx"
        self._last_rx = received_at
        self._last_feedback = {"status": "matched", "source": "verified",
                               "device_code": self._device_code, "state": state,
                               "nearest": [], "received_at": received_at}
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
        self._last_feedback = {"status": result["status"], "source": "candidate",
                               "device_code": self._device_code,
                               "state": result["state"], "nearest": self._last_1692_probe["nearest_unverified"],
                               "received_at": received_at}
        self.async_write_ha_state()

    def _require_tx(self):
        if self._rx_profile and not self._rx_profile["tx_enabled"]:
            raise HomeAssistantError("This profile is RX-only; independent TX templates are required")

    def _swing_modes_for(self, mode, fan):
        branch = self._commands.get(mode, {}).get(fan, {})
        return list(branch) if branch and all(isinstance(value, dict) for value in branch.values()) else []

    def _fans_for(self, mode):
        if self._legacy_profile:
            usable = {ref["state"].get("fan") for ref in self._rx_profile["candidate_references"]
                      if ref["state"].get("mode") == mode}
            return [fan for fan in self._commands.get(mode, {}) if fan in usable]
        return list(self._commands.get(mode, {}))

    def _command_for_state(self, mode, temperature, fan, swing=None):
        if mode == HVACMode.OFF:
            return self._commands["off"]
        branch = self._commands[mode][fan]
        if self._legacy_profile and self._swing_modes_for(mode, fan):
            branch = branch[swing]
        return branch[format(temperature, "g")]

    def _valid_swing(self, mode, fan, swing=None):
        swings = self._swing_modes_for(mode, fan)
        return (swing if swing in swings else (swings[0] if swings else None))

    async def _send_v2_state(self, mode, temperature, fan, swing=None):
        self._require_tx()
        try:
            swing = self._valid_swing(mode, fan, swing)
            command = self._command_for_state(mode, temperature, fan, swing)
        except (KeyError, TypeError, ValueError) as err:
            raise HomeAssistantError("No TX template for the requested state") from err
        state = ({"power": "off", "mode": None, "fan": None, "temperature": None}
                 if mode == HVACMode.OFF else
                 {"power": "on", "mode": mode, "fan": fan, "swing": swing,
                  "temperature": temperature})
        last_rx = self._last_rx
        await self._controller.send({"tx": command} if self._legacy_profile else command, state=state)
        if self._last_rx != last_rx:
            return  # A different remote state captured during guard takes precedence.
        # Optimistic after publish + experimental guard; never an AC acknowledgment.
        self._hvac_mode, self._target_temperature, self._current_fan_mode = mode, temperature, fan
        self._current_swing_mode = swing
        if mode != HVACMode.OFF:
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
        return self._target_temperature

    @property
    def target_temperature_step(self):
        """Return the supported step of target temperature."""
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
        """Return the list of available fan modes."""
        if self._rx_profile:
            mode = (self._hvac_mode if self._hvac_mode != HVACMode.OFF else
                    self._last_on_operation or self._operation_modes[1])
            return self._fans_for(mode)
        return self._fan_modes

    @property
    def fan_mode(self):
        """Return the fan setting."""
        return self._current_fan_mode

    @property
    def swing_modes(self):
        """Return the swing modes currently supported for this device."""
        if self._rx_profile:
            mode = (self._hvac_mode if self._hvac_mode != HVACMode.OFF else
                    self._last_on_operation or self._operation_modes[1])
            return self._swing_modes_for(mode, self._current_fan_mode)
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
            **({'state_source': self._state_source, 'last_remote_rx': self._last_rx}
               if self._rx_profile else {}),
            **({'smartir_1692_probe': self._last_1692_probe,
                'smartir_1692_invalid_codes': len(self._rx_profile['probe_invalid'])}
               if self._rx_profile and self._rx_profile.get('probe_references') else {}),
            **({'smartir_feedback': self._last_feedback,
                'smartir_feedback_invalid_commands': len(self._rx_profile.get('candidate_invalid', self._rx_profile.get('probe_invalid', ()))),
                'smartir_feedback_verified_states': len(self._rx_profile['references'])}
               if self._rx_profile and self._last_feedback else {}),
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
                branch = self._commands.get(last_mode, {}).get(fan, {})
                if self._legacy_profile and self._swing_modes_for(last_mode, fan):
                    branch = branch.get(self._valid_swing(last_mode, fan, self._current_swing_mode), {})
                if format(temperature, "g") not in branch:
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
                self._current_swing_mode = self._valid_swing(self._last_on_operation, fan_mode, self._current_swing_mode)
                self.async_write_ha_state()
            else:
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
