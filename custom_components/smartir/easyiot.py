"""Easyiot ZB-IR01 protocol framing, AC catalog lookup, discovery, and MQTT helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import logging
from pathlib import Path
import threading

from homeassistant.components import mqtt
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from . import codes_loader
from .zs06 import validate_topic

_LOGGER = logging.getLogger(__name__)

CONTROLLER_TYPE_EASYIOT = "easyiot"
CONTROLLER_TYPE_ZS06 = "zs06"
EASYIOT_CLIMATE_DEVICE_CODE = 9999
EASYIOT_CATALOG_PATH = Path(__file__).parent / "easyiot_ac_catalog.json"

EASYIOT_ERROR_CODES = {
    "01": "Undefined other exception",
    "e0": "No remote control created",
    "e1": "Button state not supported",
    "e2": "Current air conditioner mode does not support this button",
    "e3": "Abnormal data packet loading",
    "e4": "Wrong kfid",
    "e5": "Incorrect remote status",
    "e6": "Current remote control does not have this button",
    "e7": "Device type does not support learning",
    "e8": "No learning data for keys",
    "e9": "Received length inconsistent with data packet length",
    "ea": "Incorrect validation",
    "eb": "Packet too large and cannot be saved",
    "ee": "One-click code matching timeout",
}

_TEST_ACTIONS = {
    "test_on": ("on", "ON"),
    "test_lower": ("16", "16°C"),
    "test_higher": ("30", "30°C"),
    "test_off": ("off", "OFF"),
}

_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE: dict[Path, list[dict]] = {}


def normalize_base_topic(topic: str) -> str:
    """Validate and return an MQTT base topic without a trailing /set."""
    if not isinstance(topic, str):
        raise ValueError("controller_data: expected MQTT topic string")
    cleaned = topic.strip()
    if cleaned.endswith("/set"):
        cleaned = cleaned[:-4]
    return validate_topic(cleaned)


def publish_topic(base_or_set_topic: str) -> str:
    """Return the /set MQTT topic for publishing commands."""
    if not isinstance(base_or_set_topic, str):
        raise ValueError("controller_data: expected MQTT topic string")
    cleaned = base_or_set_topic.strip()
    if cleaned.endswith("/set"):
        base = normalize_base_topic(cleaned)
        return f"{base}/set"
    return f"{validate_topic(cleaned)}/set"


def calc_xor(data: bytes) -> int:
    """Calculate BCC XOR checksum across bytes."""
    xor_val = 0
    for byte in data:
        xor_val ^= byte
    return xor_val


def build_frame(cmd: int, d1: int, d2: int, d3: int, d4: int) -> str:
    """Build a 6-byte (12 hex char) Easyiot ZB-IR01 frame with trailing XOR."""
    body = bytes((cmd & 0xFF, d1 & 0xFF, d2 & 0xFF, d3 & 0xFF, d4 & 0xFF))
    return (body + bytes((calc_xor(body),))).hex()


def validate_frame(frame_hex: str) -> bytes | None:
    """Return 6-byte frame if hex is valid and XOR matches, else None."""
    if not isinstance(frame_hex, str):
        return None
    cleaned = frame_hex.strip().lower()
    if len(cleaned) != 12:
        return None
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError:
        return None
    if len(raw) != 6 or calc_xor(raw[:5]) != raw[5]:
        return None
    return raw


def normalize_kfid_hex(value: str) -> str:
    """Normalize a 1-4 hex digit kfid (optional 0x prefix) to 4 lowercase hex chars."""
    if not isinstance(value, str):
        raise ValueError("kfid must be a hex string")
    cleaned = value.strip().lower()
    if cleaned.startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned or len(cleaned) > 4:
        raise ValueError("kfid must be 1..4 hex digits")
    try:
        num = int(cleaned, 16)
    except ValueError as err:
        raise ValueError("kfid must be valid hexadecimal") from err
    if not 0 <= num <= 0xFFFF:
        raise ValueError("kfid out of range")
    return f"{num:04x}"


def build_create_ac_command(kfid_hex: str) -> str:
    """Build 0x80 create AC remote command for a 4-char hex kfid."""
    norm = normalize_kfid_hex(kfid_hex)
    hi = int(norm[:2], 16)
    lo = int(norm[2:], 16)
    return build_frame(0x80, 0x01, hi, lo, 0x00)


def build_match_ac_command() -> str:
    """Build 0x81 one-click AC remote matching command."""
    return build_frame(0x81, 0x01, 0x00, 0x00, 0x00)


def build_feedback_enable_command(enabled: bool) -> str:
    """Build 0x82 AC status feedback enable (0x01) / disable (0x00) command."""
    return build_frame(0x82, 0x01 if enabled else 0x00, 0x00, 0x00, 0x00)


def build_sync_state_command(param_type: int, value: int) -> str:
    """Build 0x8F AC feedback state sync command."""
    return build_frame(0x8F, 0x01, param_type, value, 0x00)


def build_match_response(kfid_hex: str) -> str:
    """Build 0x06 0x89 matching success response frame for a kfid."""
    norm = normalize_kfid_hex(kfid_hex)
    hi = int(norm[:2], 16)
    lo = int(norm[2:], 16)
    return build_frame(0x06, 0x89, hi, lo, 0x00)


def _parse_single_frame(frame_hex: str) -> dict | None:
    """Parse and XOR-verify a single 6-byte ZB-IR01 last_received_command frame."""
    raw = validate_frame(frame_hex)
    if raw is None:
        return None
    cleaned = raw.hex()
    cmd = raw[0]
    if cmd == 0x06:
        status = raw[1]
        if status == 0x89:
            kfid_dec = (raw[2] << 8) | raw[3]
            return {
                "type": "ok",
                "kfid_hex": f"{raw[2]:02x}{raw[3]:02x}",
                "kfid_dec": kfid_dec,
                "code": f"{kfid_dec:04d}",
                "raw": cleaned,
            }
        if status == 0xE0:
            err_hex = f"{raw[2]:02x}"
            return {
                "type": "error",
                "error_code": err_hex,
                "reason": EASYIOT_ERROR_CODES.get(err_hex, "Unknown error"),
                "raw": cleaned,
            }
        return None
    if cmd == 0x08:
        return {
            "type": "ac_status",
            "power_idx": raw[1],
            "mode_idx": raw[2],
            "temp_idx": raw[3],
            "fan_idx": raw[4],
            "raw": cleaned,
        }
    return None


def parse_response_frames(frame_hex: str) -> list[dict]:
    """Parse one or more concatenated 6-byte (12 hex char) ZB-IR01 frames."""
    if not isinstance(frame_hex, str):
        return []
    cleaned = frame_hex.strip().lower()
    if len(cleaned) < 12 or len(cleaned) % 12 != 0:
        return []
    parsed_frames = []
    for offset in range(0, len(cleaned), 12):
        parsed = _parse_single_frame(cleaned[offset:offset + 12])
        if parsed is not None:
            parsed_frames.append(parsed)
    return parsed_frames


def parse_response_frame(frame_hex: str) -> dict | None:
    """Parse and XOR-verify the first valid 6-byte ZB-IR01 frame."""
    frames = parse_response_frames(frame_hex)
    return frames[0] if frames else None


def clear_easyiot_catalog_cache() -> None:
    """Clear the cached Easyiot AC catalog."""
    with _CATALOG_LOCK:
        _CATALOG_CACHE.clear()


def load_easyiot_ac_catalog(path: Path | None = None) -> list[dict]:
    """Load the compact Easyiot AC brand-range catalog."""
    target = Path(path) if path is not None else EASYIOT_CATALOG_PATH
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(target)
    if cached is not None:
        return [dict(item) for item in cached]
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("Invalid easyiot AC catalog")
    entries = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        brand = item.get("brand")
        ranges = item.get("ranges")
        if isinstance(brand, str) and brand.strip() and isinstance(ranges, list):
            clean_ranges = [(int(r[0]), int(r[1])) for r in ranges if isinstance(r, (list, tuple)) and len(r) == 2]
            entries.append({"brand": brand.strip(), "ranges": clean_ranges})
    with _CATALOG_LOCK:
        _CATALOG_CACHE[target] = entries
    return [dict(item) for item in entries]


def list_easyiot_brands(path: Path | None = None) -> list[str]:
    """Return sorted Easyiot AC brand names."""
    return sorted((item["brand"] for item in load_easyiot_ac_catalog(path)), key=str.casefold)


def _format_catalog_item(brand: str, dec_code: int) -> dict:
    kfid_hex = f"{dec_code:04x}"
    return {
        "brand": brand,
        "code": f"{dec_code:04d}",
        "hass_code": kfid_hex,
        "full_code": build_create_ac_command(kfid_hex),
        "code_matching": build_match_response(kfid_hex),
    }


def list_easyiot_brand_codes(brand: str, path: Path | None = None) -> list[dict]:
    """Expand all kfid items for a given Easyiot brand."""
    target = brand.strip().casefold()
    items = []
    for entry in load_easyiot_ac_catalog(path):
        if entry["brand"].strip().casefold() == target:
            for start, end in entry["ranges"]:
                for dec_code in range(start, end + 1):
                    items.append(_format_catalog_item(entry["brand"], dec_code))
    return items


def lookup_kfid(kfid_hex: str, path: Path | None = None) -> list[dict]:
    """Return matching catalog entries for a 4-char hex kfid."""
    norm = normalize_kfid_hex(kfid_hex)
    dec_code = int(norm, 16)
    matches = []
    for entry in load_easyiot_ac_catalog(path):
        for start, end in entry["ranges"]:
            if start <= dec_code <= end:
                matches.append(_format_catalog_item(entry["brand"], dec_code))
                break
    return matches


async def async_match_ac(hass, base_topic: str, *, timeout: float = 30.0) -> dict:
    """Trigger one-click AC matching (0x81) and wait for 0x06 response."""
    topic = normalize_base_topic(base_topic)
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    @callback
    def _on_msg(msg):
        if getattr(msg, "retain", False) or future.done():
            return
        payload = getattr(msg, "payload", None)
        if not payload:
            return
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        raw_cmd = data.get("last_received_command")
        if not raw_cmd:
            return
        _LOGGER.debug(
            "Easyiot ZB-IR01 matching rx on %s (retain=%s): %s",
            topic,
            getattr(msg, "retain", False),
            raw_cmd,
        )
        for parsed in parse_response_frames(raw_cmd):
            if parsed["type"] in ("ok", "error") and not future.done():
                future.set_result(parsed)
                break

    cmd = build_match_ac_command()
    unsub = await mqtt.async_subscribe(hass, topic, _on_msg, qos=0)
    try:
        _LOGGER.info(
            "Easyiot ZB-IR01 matching started on %s (command=%s, timeout=%.0fs)",
            topic,
            cmd,
            timeout,
        )
        await mqtt.async_publish(
            hass,
            publish_topic(topic),
            json.dumps({"send_command": cmd}),
            qos=0,
            retain=False,
        )
        try:
            async with asyncio.timeout(timeout):
                result = await future
        except TimeoutError:
            _LOGGER.warning(
                "Easyiot ZB-IR01 matching timed out after %.0fs on %s (no 0x06 response received)",
                timeout,
                topic,
            )
            raise
    finally:
        unsub()

    _LOGGER.info("Easyiot ZB-IR01 matching result on %s: %s", topic, result)

    if result["type"] == "error":
        raise HomeAssistantError(
            f"ZB-IR01 matching failed ({result['error_code']}): {result['reason']}"
        )
    return {
        "kfid_hex": result["kfid_hex"],
        "kfid_dec": result["kfid_dec"],
        "code": result["code"],
        "matches": lookup_kfid(result["kfid_hex"]),
    }


async def async_test_ac_command(
    hass,
    base_topic: str,
    kfid_hex: str,
    action: str,
    *,
    delay: float = 0.5,
    already_initialized: bool = False,
) -> str:
    """Initialize kfid on ZB-IR01 (if needed) and send one test command from 9999.json."""
    if action not in _TEST_ACTIONS:
        raise ValueError(f"Unsupported test action: {action}")
    topic = normalize_base_topic(base_topic)
    norm_kfid = normalize_kfid_hex(kfid_hex)
    raw_text = await hass.async_add_executor_job(
        codes_loader.load_codebook_text, "climate", EASYIOT_CLIMATE_DEVICE_CODE
    )
    if raw_text is None:
        raise HomeAssistantError("Easyiot 9999.json codebook is missing")
    codebook = json.loads(raw_text)
    commands = codebook.get("commands") or {}
    cmd_key, pretty = _TEST_ACTIONS[action]
    if cmd_key not in commands:
        raise HomeAssistantError(f"Easyiot 9999.json missing command '{cmd_key}'")

    set_topic = publish_topic(topic)
    if not already_initialized:
        await mqtt.async_publish(
            hass,
            set_topic,
            json.dumps({"send_command": build_create_ac_command(norm_kfid)}),
            qos=0,
            retain=False,
        )
        if delay > 0:
            await asyncio.sleep(delay)
    await mqtt.async_publish(
        hass,
        set_topic,
        json.dumps({"send_command": commands[cmd_key]}),
        qos=0,
        retain=False,
    )
    return f"{pretty} (kfid {norm_kfid})"


def _classify_model(
    model: str | None,
    manufacturer: str | None,
    model_id: str | None = None,
) -> str | None:
    combined = f"{model or ''} {model_id or ''}".lower()
    mfr_l = (manufacturer or "").lower()
    if "zb-ir01" in combined or (
        "easyiot" in mfr_l
        and ("ir" in combined or "infrared" in combined or not combined.strip())
    ):
        return CONTROLLER_TYPE_EASYIOT
    if any(tok in combined for tok in ("ufo-r4z", "ts1201", "zs06")):
        return CONTROLLER_TYPE_ZS06
    return None


def _classify_z2m_bridge_device(dev: dict) -> str | None:
    definition = dev.get("definition") if isinstance(dev.get("definition"), dict) else {}
    ctrl_type = _classify_model(
        definition.get("model") or dev.get("model_id"),
        definition.get("vendor") or dev.get("manufacturer"),
        dev.get("model_id"),
    )
    if ctrl_type is not None:
        return ctrl_type
    exposes = definition.get("exposes")
    if isinstance(exposes, list):
        for exp in exposes:
            if not isinstance(exp, dict):
                continue
            prop = str(exp.get("name") or exp.get("property") or "").lower()
            if prop in ("last_received_command", "send_command"):
                return CONTROLLER_TYPE_EASYIOT
            if prop in ("learned_ir_code", "learned_ir_timings", "learn_ir_code"):
                return CONTROLLER_TYPE_ZS06
    return None


def _z2m_ieee_for_device(device) -> str:
    for domain, ident in getattr(device, "identifiers", ()) or ():
        if domain == "mqtt" and isinstance(ident, str) and ident.startswith("zigbee2mqtt_"):
            ieee = ident[len("zigbee2mqtt_"):].strip()
            if ieee:
                return ieee
    return ""


def _z2m_base_topic_for_device(device) -> str | None:
    name = getattr(device, "name", None)
    if isinstance(name, str) and name.strip():
        cleaned = name.strip()
        if cleaned.startswith("zigbee2mqtt/"):
            return cleaned
        return f"zigbee2mqtt/{cleaned}"
    ieee = _z2m_ieee_for_device(device)
    if ieee:
        return f"zigbee2mqtt/{ieee}"
    return None


def discover_ir_controllers(hass) -> dict[str, dict]:
    """Discover Zigbee2MQTT IR hubs (UFO-R4Z / ZB-IR01) from HA registries."""
    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er
    except ImportError:
        return {}

    try:
        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
    except Exception:
        return {}

    devices = getattr(dev_reg, "devices", None)
    if not isinstance(devices, Mapping):
        return {}

    ent_by_device: dict[str, list] = {}
    entities = getattr(ent_reg, "entities", None)
    if isinstance(entities, Mapping):
        for ent in entities.values():
            dev_id = getattr(ent, "device_id", None)
            if dev_id:
                ent_by_device.setdefault(dev_id, []).append(ent)

    discovered: dict[str, dict] = {}
    for dev_id, device in devices.items():
        identifiers = getattr(device, "identifiers", ()) or ()
        is_z2m = any(
            d == "mqtt" and isinstance(i, str) and i.startswith("zigbee2mqtt_")
            for d, i in identifiers
        )
        if not is_z2m:
            continue
        ctrl_type = _classify_model(
            getattr(device, "model", None),
            getattr(device, "manufacturer", None),
            getattr(device, "model_id", None),
        )
        if ctrl_type is None:
            for ent in ent_by_device.get(dev_id, ()):
                uid = (getattr(ent, "unique_id", None) or "").lower()
                if uid.endswith(("_last_received_command", "_send_command")):
                    ctrl_type = CONTROLLER_TYPE_EASYIOT
                    break
                if uid.endswith(("_learned_ir_code", "_learned_ir_timings", "_learn_ir_code")):
                    ctrl_type = CONTROLLER_TYPE_ZS06
                    break
        if ctrl_type is None:
            continue
        topic = _z2m_base_topic_for_device(device)
        if not topic:
            continue
        try:
            topic = normalize_base_topic(topic)
        except ValueError:
            continue
        ieee_address = _z2m_ieee_for_device(device)
        friendly_name = (getattr(device, "name", None) or "").strip()
        description = (getattr(device, "name_by_user", None) or "").strip()
        discovered[topic] = {
            "controller_type": ctrl_type,
            "name": description or friendly_name or topic,
            "friendly_name": friendly_name or topic.rsplit("/", 1)[-1],
            "description": description,
            "ieee_address": ieee_address,
            "model": getattr(device, "model_id", None) or getattr(device, "model", None) or "",
        }
    return discovered


async def async_fetch_z2m_bridge_devices(
    hass, *, base_topic: str = "zigbee2mqtt", timeout: float = 0.6
) -> list[dict]:
    """Read retained Zigbee2MQTT bridge/devices list if MQTT is available."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    @callback
    def _on_msg(msg):
        if future.done():
            return
        payload = getattr(msg, "payload", None)
        if not payload:
            return
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            return
        if isinstance(data, list) and not future.done():
            future.set_result(data)

    unsub = None
    try:
        unsub = await mqtt.async_subscribe(hass, f"{base_topic}/bridge/devices", _on_msg, qos=0)
        async with asyncio.timeout(timeout):
            result = await future
        return result if isinstance(result, list) else []
    except Exception:
        return []
    finally:
        if unsub is not None:
            unsub()


async def async_discover_ir_controllers(
    hass, *, base_topic: str = "zigbee2mqtt", timeout: float = 0.6
) -> dict[str, dict]:
    """Discover Z2M IR hubs from HA registries and enrich from Z2M bridge/devices."""
    discovered = discover_ir_controllers(hass)
    prefixes = [base_topic]
    for topic in discovered:
        if "/" in topic:
            prefix = topic.split("/", 1)[0]
            if prefix and prefix not in prefixes:
                prefixes.append(prefix)

    for prefix in prefixes:
        bridge_devices = await async_fetch_z2m_bridge_devices(
            hass, base_topic=prefix, timeout=timeout
        )
        for dev in bridge_devices:
            if not isinstance(dev, dict) or dev.get("type") == "Coordinator":
                continue
            friendly_name = (dev.get("friendly_name") or "").strip()
            ieee = (dev.get("ieee_address") or "").strip()
            desc = (dev.get("description") or "").strip()
            ident_part = friendly_name or ieee
            if not ident_part:
                continue
            try:
                topic = normalize_base_topic(f"{prefix}/{ident_part}")
            except ValueError:
                continue
            existing = discovered.get(topic, {})
            ctrl_type = _classify_z2m_bridge_device(dev) or existing.get("controller_type")
            if ctrl_type is None:
                continue
            definition = dev.get("definition") if isinstance(dev.get("definition"), dict) else {}
            merged_desc = desc or existing.get("description", "")
            merged_friendly = friendly_name or existing.get("friendly_name") or topic.rsplit("/", 1)[-1]
            merged_ieee = ieee or existing.get("ieee_address", "")
            merged_model = (
                definition.get("model")
                or dev.get("model_id")
                or existing.get("model")
                or ""
            )
            discovered[topic] = {
                "controller_type": ctrl_type,
                "name": merged_desc or merged_friendly or topic,
                "friendly_name": merged_friendly,
                "description": merged_desc,
                "ieee_address": merged_ieee,
                "model": merged_model,
            }
    return discovered


def format_controller_label(
    topic: str, info: dict, *, in_yaml: bool = False, configured: bool = False
) -> str:
    """Format a user-friendly dropdown label showing description/friendly_name and IEEE ID."""
    desc = (info.get("description") or "").strip()
    friendly = (info.get("friendly_name") or "").strip()
    ieee = (info.get("ieee_address") or "").strip()

    if (
        desc
        and friendly
        and ieee
        and friendly.lower() != ieee.lower()
        and desc.lower() != friendly.lower()
    ):
        base = f"{desc} — {friendly} ({ieee})"
    elif desc and (ieee or friendly):
        ident = ieee or friendly
        base = f"{desc} ({ident})" if desc.lower() != ident.lower() else desc
    elif friendly and ieee and friendly.lower() != ieee.lower():
        base = f"{friendly} ({ieee})"
    else:
        base = friendly or ieee or topic

    if in_yaml:
        base = f"{base} [YAML]"
    if configured:
        base = f"{base} [Configured]"
    return base


def _topic_slug(base_topic: str) -> str:
    tail = base_topic.rsplit("/", 1)[-1].lower()
    return "".join(ch if ch.isalnum() else "_" for ch in tail).strip("_")


def detect_controller_type(hass, base_topic: str) -> str | None:
    """Detect whether a Z2M base topic belongs to easyiot or zs06."""
    topic = normalize_base_topic(base_topic)
    discovered = discover_ir_controllers(hass)
    if topic in discovered:
        return discovered[topic]["controller_type"]

    states = getattr(hass, "states", None)
    if states is None or not callable(getattr(states, "get", None)):
        return None
    slug = _topic_slug(topic)
    if not slug:
        return None
    if (
        states.get(f"sensor.{slug}_last_received_command") is not None
        or states.get(f"text.{slug}_send_command") is not None
    ):
        return CONTROLLER_TYPE_EASYIOT
    if (
        states.get(f"sensor.{slug}_learned_ir_code") is not None
        or states.get(f"sensor.{slug}_learned_ir_timings") is not None
        or states.get(f"switch.{slug}_learn_ir_code") is not None
    ):
        return CONTROLLER_TYPE_ZS06
    return None
