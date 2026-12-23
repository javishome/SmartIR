"""Shared IR controller discovery, Zigbee2MQTT classification, labels, and topic helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json

from homeassistant.components import mqtt
from homeassistant.core import callback

from .zs06 import validate_topic

CONTROLLER_TYPE_EASYIOT = "easyiot"
CONTROLLER_TYPE_ZS06 = "zs06"

_EASYIOT_UID_MARKERS = ("_last_received_command", "_send_command")
_ZS06_UID_MARKERS = ("_learned_ir_code", "_learned_ir_timings", "_learn_ir_code")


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


def _matches_uid_marker(uid: str, markers: tuple[str, ...]) -> bool:
    return any(uid.endswith(marker) or f"{marker}_" in uid for marker in markers)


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
    if any(tok in combined for tok in ("ufo-r4z", "ts1201", "zs06", "javis-ir-g1", "javis_ir_g1")):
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
    """Discover Zigbee2MQTT IR hubs (UFO-R4Z / JAVIS-IR-G1 / ZB-IR01) from HA registries."""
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
                if _matches_uid_marker(uid, _EASYIOT_UID_MARKERS):
                    ctrl_type = CONTROLLER_TYPE_EASYIOT
                    break
                if _matches_uid_marker(uid, _ZS06_UID_MARKERS):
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
        or states.get(f"button.{slug}_switch_learn_ir_code") is not None
        or states.get(f"infrared.{slug}_learned_ir_timings") is not None
    ):
        return CONTROLLER_TYPE_ZS06
    return None
