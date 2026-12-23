import aiofiles
import aiohttp
import asyncio
import binascii
from packaging.version import Version
import json
import logging
import os.path
import requests
import struct
import voluptuous as vol

from aiohttp import ClientSession
from homeassistant.const import (
    ATTR_FRIENDLY_NAME, __version__ as current_ha_version)
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ConfigEntryError, ConfigEntryNotReady

_LOGGER = logging.getLogger(__name__)

DOMAIN = 'smartir'
YAML_CLIMATE_CONTROLLERS_KEY = "smartir_yaml_climates"
VERSION = '2026.12.0'
DEFAULT_BRANCH = 'master'
UPDATE_BRANCHES = [DEFAULT_BRANCH]
MANIFEST_URL = (
    "https://raw.githubusercontent.com/"
    "javishome/SmartIR/{}/"
    "custom_components/smartir/manifest.json")
CODES_BASE_URL = (
    "https://raw.githubusercontent.com/"
    "javishome/SmartIR/" + DEFAULT_BRANCH + "/"
    "codes/")
COMPONENT_ABS_DIR = os.path.dirname(
    os.path.abspath(__file__))

CONF_CHECK_UPDATES = 'check_updates'
CONF_UPDATE_BRANCH = 'update_branch'

CONFIG_SCHEMA = vol.Schema({
    DOMAIN: vol.Schema({
        vol.Optional(CONF_CHECK_UPDATES, default=False): cv.boolean,
        vol.Optional(CONF_UPDATE_BRANCH, default=DEFAULT_BRANCH): cv.string
    })
}, extra=vol.ALLOW_EXTRA)

SET_FEEDBACK_PAUSE_SCHEMA = vol.Schema({
    vol.Optional("entity_id"): cv.string,
    vol.Optional("controller_data"): cv.string,
    vol.Required("paused"): cv.boolean,
    vol.Optional("timeout", default=120): vol.All(
        vol.Coerce(float), vol.Range(min=5, max=1800)
    ),
})


def _safe_branch(branch):
    """Map legacy 'rc' or unknown update branches to the JAVIS fork branch."""
    return branch if branch in UPDATE_BRANCHES else DEFAULT_BRANCH


def _async_register_feedback_service(hass: HomeAssistant):
    """Register smartir.set_feedback_pause once for HC Tool external IR learning."""
    if hass.services.has_service(DOMAIN, "set_feedback_pause"):
        return

    async def _handle_set_feedback_pause(call):
        entity_id = call.data.get("entity_id")
        controller_data = call.data.get("controller_data")
        if not entity_id and not controller_data:
            raise HomeAssistantError("Provide entity_id or controller_data")

        paused = call.data["paused"]
        entity_ctrl = None
        if entity_id:
            entity_ctrl = hass.data.get("smartir_zs06_entities", {}).get(entity_id)
            if entity_ctrl is None:
                if not paused:
                    _LOGGER.debug("Ignoring idempotent unpause for inactive entity %s", entity_id)
                    return
                raise HomeAssistantError(f"No active SmartIR UFO-R4Z controller for {entity_id}")

        topic_ctrl = None
        if controller_data:
            from .zs06 import validate_topic
            try:
                topic = validate_topic(controller_data)
            except ValueError as err:
                raise HomeAssistantError(str(err)) from err
            topic_ctrl = hass.data.get("smartir_zs06", {}).get(topic)
            if topic_ctrl is None:
                if not paused:
                    _LOGGER.debug("Ignoring idempotent unpause for inactive controller %s", controller_data)
                    return
                raise HomeAssistantError(f"No active SmartIR UFO-R4Z controller for {controller_data}")

        if entity_ctrl is not None and topic_ctrl is not None and entity_ctrl is not topic_ctrl:
            raise HomeAssistantError("entity_id and controller_data refer to different controllers")

        controller = entity_ctrl or topic_ctrl
        await controller.async_set_feedback_pause(
            paused=paused, timeout=call.data["timeout"]
        )

    hass.services.async_register(
        DOMAIN, "set_feedback_pause", _handle_set_feedback_pause, schema=SET_FEEDBACK_PAUSE_SCHEMA
    )


async def async_setup(hass: HomeAssistant, config: ConfigType):
    """Set up the SmartIR component via YAML."""
    hass.data.setdefault(DOMAIN, {})
    _async_register_feedback_service(hass)

    if DOMAIN in config:
        conf = config[DOMAIN]
        check_updates = conf.get(CONF_CHECK_UPDATES, False)
        update_branch = _safe_branch(conf.get(CONF_UPDATE_BRANCH))
        await _setup_shared(hass, check_updates, update_branch)

    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up the SmartIR component from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    _async_register_feedback_service(hass)

    config = {**entry.data, **entry.options}
    if entry.data.get("kind") == "climate":
        from homeassistant.components import mqtt
        from .easyiot import EASYIOT_CLIMATE_DEVICE_CODE
        from .ir_discovery import CONTROLLER_TYPE_EASYIOT

        controller_type = config.get("controller_type", "zs06")
        if controller_type == CONTROLLER_TYPE_EASYIOT:
            device_code = config.get("device_code", EASYIOT_CLIMATE_DEVICE_CODE)
            device_data = await Helper.load_device_json(hass, "climate", device_code)
            if device_data is None:
                raise ConfigEntryNotReady(f"Easyiot device codebook {device_code} is not available")
            if not await mqtt.async_wait_for_mqtt_client(hass):
                raise ConfigEntryNotReady("MQTT integration must be configured and loaded")
            hass.data[DOMAIN][entry.entry_id] = {
                "controller_type": CONTROLLER_TYPE_EASYIOT,
                "data": device_data,
            }
        else:
            from .ir_profile import load_profile

            try:
                profile = await hass.async_add_executor_job(
                    load_profile, hass.config.config_dir, config["device_code"])
            except OSError as err:
                raise ConfigEntryNotReady("IR profile is not available") from err
            except ValueError as err:
                raise ConfigEntryError(f"Invalid IR profile: {err}") from err
            if not await mqtt.async_wait_for_mqtt_client(hass):
                raise ConfigEntryNotReady("MQTT integration must be configured and loaded")
            hass.data[DOMAIN][entry.entry_id] = profile
        try:
            await hass.config_entries.async_forward_entry_setups(entry, ["climate"])
        except BaseException:
            hass.data[DOMAIN].pop(entry.entry_id, None)
            raise
        entry.async_on_unload(entry.add_update_listener(async_reload_entry))
        return True

    check_updates = config.get(CONF_CHECK_UPDATES, False)
    update_branch = _safe_branch(config.get(CONF_UPDATE_BRANCH))

    await _setup_shared(hass, check_updates, update_branch)

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    if entry.data.get("kind") == "climate":
        unloaded = await hass.config_entries.async_unload_platforms(entry, ["climate"])
        if unloaded:
            hass.data[DOMAIN].pop(entry.entry_id, None)
        return unloaded
    return True

async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry):
    await hass.config_entries.async_reload(entry.entry_id)

async def _setup_shared(hass, check_updates, update_branch):
    """Hàm setup chung."""
    
    async def _check_updates(service):
        await _update(hass, update_branch)

    async def _update_component(service):
        await _update(hass, update_branch, True)

    # Replace handlers on reload so they use the current updater options.
    hass.services.async_register(DOMAIN, 'check_updates', _check_updates)
    hass.services.async_register(DOMAIN, 'update_component', _update_component)

    if check_updates:
        await _update(hass, update_branch, False, False)

async def _update(hass, branch, do_update=False, notify_if_latest=True):
    if do_update:
        raise HomeAssistantError("In-place update is disabled for the JAVIS feedback fork; install a reviewed bundle.")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(MANIFEST_URL.format(_safe_branch(branch))) as response:
                if response.status == 200:

                    data = await response.json(content_type='text/plain')
                    min_ha_version = data.get('homeassistant')
                    updater_meta = data.get('updater', {})
                    last_version = updater_meta.get('version') or data['version']
                    release_notes = updater_meta.get('releaseNotes', '')

                    if Version(last_version) <= Version(VERSION):
                        if notify_if_latest:
                            await hass.services.async_call(
                                "persistent_notification",
                                "create",
                                {
                                    "message": "You're already using the latest version!",
                                    "title": "SmartIR",
                                },
                            )
                        return

                    if min_ha_version and Version(current_ha_version) < Version(min_ha_version):
                        await hass.services.async_call(
                            "persistent_notification",
                            "create",
                            {
                                "message": (
                                    "There is a new version of SmartIR integration, but it is **incompatible** "
                                    "with your system. Please first update Home Assistant."
                                ),
                                "title": "SmartIR",
                            },
                        )
                        return

                    if do_update is False:
                        notes_suffix = f"\n\n **Release notes:** \n{release_notes}" if release_notes else ""
                        await hass.services.async_call(
                            "persistent_notification",
                            "create",
                            {
                                "message": (
                                    f"A new version of SmartIR integration is available ({last_version}). "
                                    "Update SmartIR via HACS or install a reviewed JAVIS bundle."
                                    f"{notes_suffix}"
                                ),
                                "title": "SmartIR",
                            },
                        )
                        return

    except Exception:
       _LOGGER.error("An error occurred while checking for updates.")

class Helper():
    @staticmethod
    async def load_device_json(hass, platform, device_code):
        """Load a platform device JSON: custom codes/ on disk -> codes_builtin.zip -> GitHub fallback."""
        from .codes_loader import load_codebook_text

        device_files_absdir = os.path.join(COMPONENT_ABS_DIR, 'codes', platform)
        device_json_path = os.path.join(device_files_absdir, f"{device_code}.json")

        if os.path.exists(device_json_path):
            try:
                async with aiofiles.open(device_json_path, mode='r') as j:
                    _LOGGER.debug(f"loading json file {device_json_path}")
                    content = await j.read()
                    device_data = json.loads(content)
                    _LOGGER.debug(f"{device_json_path} file loaded")
                    return device_data
            except Exception:
                _LOGGER.error("The device JSON file is invalid")
                return None

        try:
            builtin_content = await hass.async_add_executor_job(
                load_codebook_text, platform, device_code
            )
        except ValueError:
            builtin_content = None

        if builtin_content is not None:
            try:
                return json.loads(builtin_content)
            except Exception:
                _LOGGER.error("The device JSON file is invalid")
                return None

        _LOGGER.warning("Couldn't find the device Json file. The component will "
                        "try to download it from the GitHub repo.")
        try:
            os.makedirs(device_files_absdir, exist_ok=True)
            codes_source = CODES_BASE_URL + f"{platform}/{{}}.json"
            await Helper.downloader(codes_source.format(device_code), device_json_path)
        except Exception:
            _LOGGER.error("There was an error while downloading the device Json file. "
                          "Please check your internet connection or if the device code "
                          "exists on GitHub. If the problem still exists please "
                          "place the file manually in the proper directory.")
            return None

        try:
            async with aiofiles.open(device_json_path, mode='r') as j:
                _LOGGER.debug(f"loading json file {device_json_path}")
                content = await j.read()
                device_data = json.loads(content)
                _LOGGER.debug(f"{device_json_path} file loaded")
                return device_data
        except Exception:
            _LOGGER.error("The device JSON file is invalid")
            return None

    @staticmethod
    async def downloader(source, dest):
        async with aiohttp.ClientSession() as session:
            async with session.get(source) as response:
                if response.status == 200:
                    async with aiofiles.open(dest, mode='wb') as f:
                        await f.write(await response.read())
                else:
                    raise Exception("File not found")

    @staticmethod
    def pronto2lirc(pronto):
        codes = [int(binascii.hexlify(pronto[i:i+2]), 16) for i in range(0, len(pronto), 2)]

        if codes[0]:
            raise ValueError("Pronto code should start with 0000")
        if len(codes) != 4 + 2 * (codes[2] + codes[3]):
            raise ValueError("Number of pulse widths does not match the preamble")

        frequency = 1 / (codes[1] * 0.241246)
        return [int(round(code / frequency)) for code in codes[4:]]

    @staticmethod
    def lirc2broadlink(pulses):
        array = bytearray()

        for pulse in pulses:
            pulse = int(pulse * 269 / 8192)

            if pulse < 256:
                array += bytearray(struct.pack('>B', pulse))
            else:
                array += bytearray([0x00])
                array += bytearray(struct.pack('>H', pulse))

        packet = bytearray([0x26, 0x00])
        packet += bytearray(struct.pack('<H', len(array)))
        packet += array
        packet += bytearray([0x0d, 0x05])

        # Add 0s to make ultimate packet size a multiple of 16 for 128-bit AES encryption.
        remainder = (len(packet) + 4) % 16
        if remainder:
            packet += bytearray(16 - remainder)
        return packet
