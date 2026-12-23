"""Easyiot ZB-IR01 protocol framing, AC catalog lookup, matching, and test TX helpers."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import threading

from homeassistant.components import mqtt
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from . import codes_loader
# Backward-compatible re-exports; canonical definitions live in .ir_discovery.
from .ir_discovery import (
    CONTROLLER_TYPE_EASYIOT,
    CONTROLLER_TYPE_ZS06,
    _classify_model,
    _classify_z2m_bridge_device,
    async_discover_ir_controllers,
    async_fetch_z2m_bridge_devices,
    detect_controller_type,
    discover_ir_controllers,
    format_controller_label,
    normalize_base_topic,
    publish_topic,
)

_LOGGER = logging.getLogger(__name__)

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
