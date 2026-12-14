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
VERSION = '1.18.1.post1'
MANIFEST_URL = (
    "https://raw.githubusercontent.com/"
    "javishome/SmartIR/{}/"
    "custom_components/smartir/manifest.json")
COMPONENT_ABS_DIR = os.path.dirname(
    os.path.abspath(__file__))

CONF_CHECK_UPDATES = 'check_updates'
CONF_UPDATE_BRANCH = 'update_branch'

CONFIG_SCHEMA = vol.Schema({
    DOMAIN: vol.Schema({
        vol.Optional(CONF_CHECK_UPDATES, default=False): cv.boolean,
        vol.Optional(CONF_UPDATE_BRANCH, default='master'): vol.In(
            ['master', 'rc'])
    })
}, extra=vol.ALLOW_EXTRA)

async def async_setup(hass: HomeAssistant, config: ConfigType):
    """Set up the SmartIR component via YAML."""
    hass.data.setdefault(DOMAIN, {})
    
    if DOMAIN in config:
        conf = config[DOMAIN]
        check_updates = conf.get(CONF_CHECK_UPDATES, False)
        update_branch = conf.get(CONF_UPDATE_BRANCH, 'master')
        await _setup_shared(hass, check_updates, update_branch)
        
    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up the SmartIR component from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    config = {**entry.data, **entry.options}
    if entry.data.get("kind") == "climate":
        from homeassistant.components import mqtt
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
    update_branch = config.get(CONF_UPDATE_BRANCH, 'master')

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
            async with session.get(MANIFEST_URL.format(branch)) as response:
                if response.status == 200:
                    
                    data = await response.json(content_type='text/plain')
                    min_ha_version = data['homeassistant']
                    last_version = data['updater']['version']
                    release_notes = data['updater']['releaseNotes']

                    if Version(last_version) <= Version(VERSION):
                        if notify_if_latest:
                            hass.components.persistent_notification.async_create(
                                "You're already using the latest version!", 
                                title='SmartIR')
                        return

                    if Version(current_ha_version) < Version(min_ha_version):
                        hass.components.persistent_notification.async_create(
                            "There is a new version of SmartIR integration, but it is **incompatible** "
                            "with your system. Please first update Home Assistant.", title='SmartIR')
                        return

                    if do_update is False:
                        hass.components.persistent_notification.async_create(
                            "A new version of SmartIR integration is available ({}). "
                            "Install a reviewed JAVIS bundle to update "
                            "the integration. \n\n **Release notes:** \n{}"
                            .format(last_version, release_notes), title='SmartIR')
                        return

    except Exception:
       _LOGGER.error("An error occurred while checking for updates.")

class Helper():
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
