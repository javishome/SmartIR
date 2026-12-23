"""Keep the updater entry; add one UI-configured climate per IR controller."""
import asyncio
from functools import partial
import logging
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from . import (
    DOMAIN,
    CONF_CHECK_UPDATES,
    CONF_UPDATE_BRANCH,
    DEFAULT_BRANCH,
    UPDATE_BRANCHES,
    YAML_CLIMATE_CONTROLLERS_KEY,
)
from .easyiot import (
    EASYIOT_CLIMATE_DEVICE_CODE,
    async_match_ac,
    async_test_ac_command,
    list_easyiot_brand_codes,
    list_easyiot_brands,
    lookup_kfid,
    normalize_kfid_hex,
)
from .ir_discovery import (
    CONTROLLER_TYPE_EASYIOT,
    CONTROLLER_TYPE_ZS06,
    async_discover_ir_controllers,
    detect_controller_type,
    discover_ir_controllers,
    format_controller_label,
    normalize_base_topic,
)
from .ir_profile import (bundled_catalog, load_profile, match_bundled_manufacturer,
                         profile_test_reference, signed_timings, verify_labeled_holdout,
                         warm_manufacturer_match_cache, write_verified_overlay)
from .zs06 import ZS06Controller

try:
    from homeassistant.helpers import selector as ha_selector
except ImportError:
    ha_selector = None

_LOGGER = logging.getLogger(__name__)


class ControllerUsedByYamlError(ValueError):
    """Raised when an MQTT controller topic is already used by a YAML SmartIR climate entity."""


class ControllerAlreadyConfiguredError(ValueError):
    """Raised when an MQTT controller topic is already configured by another SmartIR climate entry."""

CONTROLLER_TYPE_LABELS = {
    "auto": "Auto-detect from Zigbee2MQTT (Recommended)",
    "zs06": "UFO-R4Z / ZS06 (SmartIR 2-way)",
    "easyiot": "Easyiot ZB-IR01 (Built-in library + native feedback)",
}

SELECTABLE_CONTROLLER_TYPE_LABELS = {
    CONTROLLER_TYPE_ZS06: CONTROLLER_TYPE_LABELS[CONTROLLER_TYPE_ZS06],
    CONTROLLER_TYPE_EASYIOT: CONTROLLER_TYPE_LABELS[CONTROLLER_TYPE_EASYIOT],
}

SETUP_MODE_LABELS = {
    "match": "Quick setup with physical remote (Recommended)",
    "manual": "Choose brand manually",
}

EASYIOT_CAPTURE_ACTIONS = {
    "match": "Start remote matching (29s)",
    "manual": "Skip matching and choose brand manually",
}

FEEDBACK_MODE_LABELS = {
    "protocol": "Auto sync from remote (Recommended)",
    "verified": "Verified learned states only",
    "observe": "Observe / diagnostic only (no state change)",
    "off": "Off (HA control only)",
    "native": "Native ZB-IR01 remote feedback (Recommended)",
}

ZS06_FEEDBACK_MODE_LABELS = {
    key: label for key, label in FEEDBACK_MODE_LABELS.items() if key != "native"
}

EASYIOT_FEEDBACK_MODE_LABELS = {
    "native": FEEDBACK_MODE_LABELS["native"],
    "off": FEEDBACK_MODE_LABELS["off"],
}

CAPTURE_SECOND_ACTIONS = {
    "capture_temp_up": "Capture 2nd press: Temp + (Recommended)",
    "continue": "Skip 2nd press and choose code now",
    "retry": "Retry 1st capture",
}

REVIEW_ACTIONS = {
    "test_on": "Test a valid ON state",
    "test_lower": "Test the lowest temperature",
    "test_higher": "Test the highest temperature",
    "test_off": "Test OFF",
    "capture_reference": "Capture the remote once for the tested state",
    "capture_holdout": "Capture the same remote state a second time",
    "save": "Save climate",
}

EASYIOT_REVIEW_ACTIONS = {
    "test_on": REVIEW_ACTIONS["test_on"],
    "test_lower": REVIEW_ACTIONS["test_lower"],
    "test_higher": REVIEW_ACTIONS["test_higher"],
    "test_off": REVIEW_ACTIONS["test_off"],
    "change_code": "Try another code for this brand",
    "save": REVIEW_ACTIONS["save"],
}


def _translated_select(options, fallback_labels, translation_key):
    if getattr(ha_selector, "SelectSelector", None) is not None:
        return ha_selector.SelectSelector(
            ha_selector.SelectSelectorConfig(
                options=list(options),
                mode=ha_selector.SelectSelectorMode.DROPDOWN,
                translation_key=translation_key,
            )
        )
    return vol.In(fallback_labels)


def _feedback_mode_selector(include_candidate=False):
    options = list(ZS06_FEEDBACK_MODE_LABELS)
    if include_candidate:
        options.append("candidate")
    labels = dict(ZS06_FEEDBACK_MODE_LABELS)
    if include_candidate:
        labels["candidate"] = "Candidate (legacy diagnostic)"
    return _translated_select(options, labels, "feedback_mode")


def _easyiot_feedback_mode_selector():
    return _translated_select(
        EASYIOT_FEEDBACK_MODE_LABELS, EASYIOT_FEEDBACK_MODE_LABELS, "feedback_mode"
    )


def _format_top_match_summary(result, catalog):
    """Build a concise summary of top matched codebook(s) and decoded IR state."""
    candidates = result.get("candidates") or ()
    decoded = result.get("decoded")
    proto_txt = ""
    if isinstance(decoded, dict) and decoded.get("checksum_ok"):
        parts = [decoded.get("protocol") or decoded.get("brand") or ""]
        if decoded.get("mode"):
            parts.append(str(decoded["mode"]))
        temp = decoded.get("temperature")
        if temp is not None:
            parts.append(f"{temp:g}°C" if isinstance(temp, (int, float)) else f"{temp}°C")
        proto_txt = " · ".join(p for p in parts if p)
    if not candidates:
        return f"0 ({proto_txt})" if proto_txt else "0"
    by_code = {item["device_code"]: item for item in catalog}
    formatted = []
    for idx, cand in enumerate(candidates[:2]):
        code = cand["device_code"]
        item = by_code.get(code)
        pct = round(cand.get("similarity", 0.0) * 100)
        delta = ", Δ+" if cand.get("delta_match", 0) >= 0.5 else ""
        if idx == 0:
            tag = " [Custom]" if (cand.get("custom") or (item and item.get("custom"))) else ""
            models = ", ".join((item.get("models") or ())[:2]) if item else ""
            model_part = f" — {models}" if models else ""
            extra = f" · {proto_txt}" if proto_txt else ""
            formatted.append(f"★ #{code}{tag}{model_part} ({pct}%{delta}{extra})")
        else:
            formatted.append(f"#{code} ({pct}%{delta})")
    return "; ".join(formatted)


def updater_schema(current):
    branch = current.get(CONF_UPDATE_BRANCH, DEFAULT_BRANCH)
    if branch not in UPDATE_BRANCHES:
        branch = DEFAULT_BRANCH
    return vol.Schema({
        vol.Optional(CONF_CHECK_UPDATES, default=current.get(CONF_CHECK_UPDATES, False)): bool,
        vol.Optional(CONF_UPDATE_BRANCH, default=branch): vol.In(UPDATE_BRANCHES),
    })


def climate_schema(current, *, is_paused=False):
    feedback_mode = current.get("feedback_mode", "verified" if current.get("feedback") else "off")
    fields = {
        vol.Required("name", default=current.get("name", "SmartIR UFO-R4Z")): str,
        vol.Required("device_code", default=current.get("device_code", 90001)): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Required("controller_data", default=current.get("controller_data", "zigbee2mqtt/0xb0e8e8fffe3b0dc6")): str,
        vol.Optional("feedback_mode", default=feedback_mode): _feedback_mode_selector(
            include_candidate=(feedback_mode == "candidate")
        ),
        vol.Optional("tx_guard", default=current.get("tx_guard", 2.0)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("stop_wait", default=current.get("stop_wait", 0.5)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("rearm_delay", default=current.get("rearm_delay", 0.0)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("converter_auto_rearm", default=current.get("converter_auto_rearm", False)): bool,
    }
    if is_paused:
        fields[vol.Optional("resume_feedback", default=True)] = bool
    return vol.Schema(fields)


def _entry_climate_topics(hass, exclude=None):
    topics = set()
    config_entries_mgr = getattr(hass, "config_entries", None)
    if config_entries_mgr is None or not callable(getattr(config_entries_mgr, "async_entries", None)):
        return topics
    for entry in config_entries_mgr.async_entries(DOMAIN):
        if entry.entry_id != exclude and entry.data.get("kind") == "climate":
            other = {**entry.data, **entry.options}
            other_topic = other.get("controller_data")
            try:
                norm_other = normalize_base_topic(other_topic) if isinstance(other_topic, str) else other_topic
            except ValueError:
                norm_other = other_topic
            if isinstance(norm_other, str) and norm_other:
                topics.add(norm_other)
    return topics


def yaml_controller_entities(hass, topic: str) -> list[str]:
    """Return sorted entity IDs / names of YAML SmartIR climate entities using this topic."""
    yaml_map = (getattr(hass, "data", None) or {}).get(YAML_CLIMATE_CONTROLLERS_KEY)
    if not isinstance(yaml_map, dict) or topic not in yaml_map:
        return []
    raw_holders = yaml_map[topic]
    if isinstance(raw_holders, dict):
        items = raw_holders.values()
    elif isinstance(raw_holders, (set, list, tuple)):
        items = raw_holders
    else:
        items = (raw_holders,)
    labels = []
    for item in items:
        if isinstance(item, str):
            label = item
        else:
            label = getattr(item, "entity_id", None) or getattr(item, "name", None) or "yaml"
        labels.append(str(label))
    return sorted(set(labels))


def controller_type_schema(current):
    default_type = current.get("controller_type", CONTROLLER_TYPE_ZS06)
    if default_type not in SELECTABLE_CONTROLLER_TYPE_LABELS:
        default_type = CONTROLLER_TYPE_ZS06
    return vol.Schema({
        vol.Required("controller_type", default=default_type): _translated_select(
            SELECTABLE_CONTROLLER_TYPE_LABELS,
            SELECTABLE_CONTROLLER_TYPE_LABELS,
            "controller_type",
        ),
    })


def hub_schema(hass, current, *, discovered=None, controller_type=None):
    if discovered is None:
        discovered = discover_ir_controllers(hass)
    if controller_type in (CONTROLLER_TYPE_ZS06, CONTROLLER_TYPE_EASYIOT):
        discovered = {
            topic: info
            for topic, info in discovered.items()
            if info.get("controller_type") == controller_type
        }
    configured_topics = _entry_climate_topics(hass)
    default_topic = current.get("controller_data")
    if not default_topic and discovered:
        default_topic = next(
            (
                topic
                for topic in discovered
                if topic not in configured_topics and not yaml_controller_entities(hass, topic)
            ),
            next(iter(discovered)),
        )
    if discovered and getattr(ha_selector, "SelectSelector", None) is not None:
        options = [
            {
                "value": topic,
                "label": format_controller_label(
                    topic,
                    info,
                    in_yaml=bool(yaml_controller_entities(hass, topic)),
                    configured=(topic in configured_topics),
                ),
            }
            for topic, info in discovered.items()
        ]
        topic_selector = ha_selector.SelectSelector(
            ha_selector.SelectSelectorConfig(
                options=options,
                mode=ha_selector.SelectSelectorMode.DROPDOWN,
                custom_value=True,
            )
        )
    else:
        topic_selector = str
    topic_key = vol.Required("controller_data", default=default_topic) if default_topic else vol.Required("controller_data")
    fields = {topic_key: topic_selector}
    if controller_type is None:
        fields[vol.Required("controller_type", default=current.get("controller_type", "auto"))] = _translated_select(
            CONTROLLER_TYPE_LABELS, CONTROLLER_TYPE_LABELS, "controller_type"
        )
    fields[vol.Required("setup_mode", default=current.get("setup_mode", "match"))] = _translated_select(
        SETUP_MODE_LABELS, SETUP_MODE_LABELS, "setup_mode"
    )
    return vol.Schema(fields)


def brand_schema(brands, default=None):
    key = vol.Required("manufacturer", default=default) if default and default in brands else vol.Required("manufacturer")
    return vol.Schema({key: vol.In(brands)})


def manufacturer_schema(catalog):
    return brand_schema(sorted({item["manufacturer"] for item in catalog}))


def easyiot_capture_schema(current):
    default_topic = current.get("controller_data", "")
    topic_key = vol.Required("controller_data", default=default_topic) if default_topic else vol.Required("controller_data")
    return vol.Schema({
        topic_key: str,
        vol.Required("action", default=current.get("action", "match")): _translated_select(
            EASYIOT_CAPTURE_ACTIONS, EASYIOT_CAPTURE_ACTIONS, "easyiot_capture_action"
        ),
    })


def easyiot_code_schema(manufacturer, matched_kfid=None, matched_entries=()):
    choices = {}
    if matched_kfid:
        norm = normalize_kfid_hex(matched_kfid)
        dec = int(norm, 16)
        brand_label = matched_entries[0]["brand"] if matched_entries else (manufacturer or "Custom / Unlisted")
        choices[norm] = f"★ {dec:04d} ({norm}) — {brand_label}"
    if manufacturer:
        for item in list_easyiot_brand_codes(manufacturer):
            kfid = item["hass_code"]
            if kfid not in choices:
                choices[kfid] = f"{item['code']} ({kfid}) — {item['brand']}"
    field = vol.Required("device_code", default=next(iter(choices))) if choices else vol.Required("device_code")
    return vol.Schema({field: vol.In(choices)})


def easyiot_review_schema(current):
    feedback_mode = current.get("feedback_mode", "native")
    if feedback_mode not in EASYIOT_FEEDBACK_MODE_LABELS:
        feedback_mode = "native"
    default_name = current.get("name") or f"SmartIR {current.get('manufacturer', 'ZB-IR01')}".strip()
    return vol.Schema({
        vol.Required("name", default=default_name): str,
        vol.Required("controller_data", default=current.get("controller_data", "")): str,
        vol.Optional("feedback_mode", default=feedback_mode): _easyiot_feedback_mode_selector(),
        vol.Required("action", default="save"): _translated_select(
            EASYIOT_REVIEW_ACTIONS, EASYIOT_REVIEW_ACTIONS, "review_action"
        ),
    })


def easyiot_options_schema(current):
    feedback_mode = current.get("feedback_mode", "native")
    if feedback_mode not in EASYIOT_FEEDBACK_MODE_LABELS:
        feedback_mode = "native"
    brand = current.get("manufacturer", "")
    model_val = current.get("model", "")
    brand_items = list_easyiot_brand_codes(brand) if brand else []
    if brand_items and getattr(ha_selector, "SelectSelector", None) is not None:
        options = [
            {
                "value": item["hass_code"],
                "label": f"{item['code']} ({item['hass_code']}) — {item['brand']}",
            }
            for item in brand_items
        ]
        model_selector = ha_selector.SelectSelector(
            ha_selector.SelectSelectorConfig(
                options=options,
                mode=ha_selector.SelectSelectorMode.DROPDOWN,
                custom_value=True,
            )
        )
    else:
        model_selector = str
    return vol.Schema({
        vol.Required("name", default=current.get("name", "SmartIR ZB-IR01")): str,
        vol.Required("model", default=model_val): model_selector,
        vol.Required("controller_data", default=current.get("controller_data", "")): str,
        vol.Optional("feedback_mode", default=feedback_mode): _easyiot_feedback_mode_selector(),
        vol.Optional("delay", default=current.get("delay", 0.5)): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=5.0)),
    })


def capture_schema(current):
    return vol.Schema({
        vol.Required("controller_data", default=current.get("controller_data", "zigbee2mqtt/0xb0e8e8fffe3b0dc6")): str,
        vol.Optional("remote_model", default=current.get("remote_model", "")): str,
    })


def capture_second_schema():
    return vol.Schema({
        vol.Required("action", default="capture_temp_up"): _translated_select(
            CAPTURE_SECOND_ACTIONS, CAPTURE_SECOND_ACTIONS, "capture_second_action"
        ),
    })


def code_schema(catalog, manufacturer, shortlisted=()):
    mfr_lower = manufacturer.strip().lower()
    brand_items = [item for item in catalog if item["manufacturer"].strip().lower() == mfr_lower]
    by_code = {item["device_code"]: item for item in brand_items}
    choices = {}
    for entry in shortlisted:
        code = entry["device_code"] if isinstance(entry, dict) else entry
        item = by_code.get(code)
        if item is None or code in choices:
            continue
        models = ", ".join(item["models"]) or item["manufacturer"]
        tag = " [Custom]" if item.get("custom") else ""
        if isinstance(entry, dict) and "similarity" in entry:
            pct = round(entry["similarity"] * 100)
            delta = ", Δ+" if entry.get("delta_match", 0) >= 0.5 else ""
            choices[code] = f"★ {code}{tag} ({pct}%{delta}) — {models}"
        else:
            choices[code] = f"★ {code}{tag} — {models}"
    for item in brand_items:
        code = item["device_code"]
        if code not in choices:
            models = ", ".join(item["models"]) or item["manufacturer"]
            tag = " [Custom]" if item.get("custom") else ""
            choices[code] = f"{code}{tag} — {models}"
    field = vol.Required("device_code", default=next(iter(choices))) if choices else vol.Required("device_code")
    return vol.Schema({field: vol.In(choices)})


def review_schema(current):
    feedback_mode = current.get("feedback_mode", "protocol")
    if feedback_mode not in ZS06_FEEDBACK_MODE_LABELS:
        feedback_mode = "observe" if feedback_mode == "candidate" else "protocol"
    return vol.Schema({
        vol.Required("name", default=current.get("name", "SmartIR UFO-R4Z")): str,
        vol.Required("controller_data", default=current.get("controller_data", "zigbee2mqtt/0xb0e8e8fffe3b0dc6")): str,
        vol.Optional("feedback_mode", default=feedback_mode): _feedback_mode_selector(include_candidate=False),
        vol.Required("action", default="save"): _translated_select(
            REVIEW_ACTIONS, REVIEW_ACTIONS, "review_action"
        ),
    })


def validate_controller(hass, topic, exclude=None):
    topic = normalize_base_topic(topic)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id != exclude and entry.data.get("kind") == "climate":
            other = {**entry.data, **entry.options}
            other_topic = other.get("controller_data")
            try:
                norm_other = normalize_base_topic(other_topic) if isinstance(other_topic, str) else other_topic
            except ValueError:
                norm_other = other_topic
            if norm_other == topic:
                existing_title = getattr(entry, "title", None) or other.get("name") or entry.entry_id
                _LOGGER.warning(
                    "Controller topic %s is already configured by SmartIR climate entry '%s'; "
                    "blocking duplicate setup (1 IR controller = 1 AC entity)",
                    topic,
                    existing_title,
                )
                raise ControllerAlreadyConfiguredError(
                    f"controller already configured by '{existing_title}'"
                )
    yaml_holders = yaml_controller_entities(hass, topic)
    if yaml_holders:
        _LOGGER.warning(
            "Controller topic %s is already configured via YAML SmartIR climate (%s); "
            "blocking duplicate Config Flow setup to avoid kfid/feedback conflicts",
            topic,
            ", ".join(yaml_holders),
        )
        raise ControllerUsedByYamlError(f"controller already configured in YAML ({', '.join(yaml_holders)})")
    return topic


async def validate_easyiot_climate(hass, values, exclude=None):
    topic = validate_controller(hass, values["controller_data"], exclude)
    values["controller_data"] = topic
    values["model"] = normalize_kfid_hex(str(values.get("model", "")))
    values["controller_type"] = CONTROLLER_TYPE_EASYIOT
    values["device_code"] = EASYIOT_CLIMATE_DEVICE_CODE
    mode = values.get("feedback_mode")
    if mode is None:
        mode = "native" if values.get("feedback", True) else "off"
    if mode not in EASYIOT_FEEDBACK_MODE_LABELS:
        raise ValueError("unsupported feedback_mode for easyiot")
    values["feedback_mode"] = mode
    values["feedback"] = mode != "off"
    delay = float(values.get("delay", 0.5))
    if not 0.0 <= delay <= 5.0:
        raise ValueError("delay out of range")
    values["delay"] = delay
    matches = await hass.async_add_executor_job(lookup_kfid, values["model"])
    if matches:
        existing_mfr = str(values.get("manufacturer") or "").strip().casefold()
        if not existing_mfr or not any(m["brand"].casefold() == existing_mfr for m in matches):
            values["manufacturer"] = matches[0]["brand"]
    else:
        values.setdefault("manufacturer", "Easyiot")


async def validate_climate(hass, values, exclude=None):
    topic = validate_controller(hass, values["controller_data"], exclude)
    values["controller_data"] = topic
    profile = await hass.async_add_executor_job(load_profile, hass.config.config_dir, values["device_code"])
    mode = values.get("feedback_mode")
    if mode is None:
        mode = "verified" if values.get("feedback") else "off"
    elif mode == "off" and values.get("feedback") is True:
        mode = "verified"  # v1 boolean migration
    values["feedback_mode"] = mode
    values["feedback"] = mode != "off"
    values.setdefault("tx_guard", 2.0)
    values.setdefault("stop_wait", 0.5)
    values.setdefault("rearm_delay", 0.0)
    values.setdefault("converter_auto_rearm", False)
    if mode != "off" and not (profile["references"] or profile.get("candidate_references")
                               or profile.get("probe_references")):
        raise ValueError("profile has no RX references")
    if mode == "off" and not profile["tx_enabled"]:
        raise ValueError("RX-only profile requires feedback enabled")


async def test_profile_tx(hass, values):
    """One reviewed TX before entry creation; no learning or RX state is applied."""
    profile = await hass.async_add_executor_job(load_profile, hass.config.config_dir, values["device_code"])
    command, label, state = await hass.async_add_executor_job(profile_test_reference, profile, values["action"])
    controller = ZS06Controller(hass, "Zigbee2MQTT-ZS06", "RawTimings", values["controller_data"], 0)
    await controller.async_start(profile, lambda *_: None, feedback=False,
                                 guard=values.get("tx_guard", 2), stop_wait=values.get("stop_wait", .5))
    try:
        await controller.send({"tx": command})
    finally:
        await controller.async_close()
    return label, state


async def capture_profile(hass, profile, topic, timeout=30):
    """Capture one user-initiated raw frame; the temporary controller owns no climate."""
    controller = ZS06Controller(hass, "Zigbee2MQTT-ZS06", "RawTimings", topic, 0)
    await controller.async_start(profile, lambda *_: None, feedback=False, guard=0, stop_wait=0)
    try:
        return await controller.async_capture(timeout)
    finally:
        await controller.async_close()


class SmartIRConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["climate", "updater"])

    async def async_step_updater(self, user_input=None):
        if any(e.data.get("kind") != "climate" for e in self._async_current_entries()):
            return self.async_abort(reason="single_instance_allowed")
        if user_input is not None:
            return self.async_create_entry(title="SmartIR", data=user_input)
        return self.async_show_form(step_id="updater", data_schema=updater_schema({}))

    async def async_step_climate(self, user_input=None):
        # Keep the old one-page path for existing automations/tests that submit a code.
        if user_input is not None and "device_code" in user_input and "setup_mode" not in user_input:
            return await self._create_climate(user_input)
        # Keep direct brand shortcut for existing UFO-R4Z tests/callers.
        if user_input is not None and "manufacturer" in user_input and "controller_data" not in user_input:
            self._controller_type = CONTROLLER_TYPE_ZS06
            self._setup_mode = "match"
            self._manufacturer = user_input["manufacturer"]
            self._warm_brand_cache(self._manufacturer)
            return await self.async_step_climate_capture()

        errors = {}
        current = getattr(self, "_hub", {})
        if user_input is not None and "controller_data" in user_input:
            current = dict(user_input)
            try:
                topic = validate_controller(self.hass, user_input["controller_data"])
            except ControllerAlreadyConfiguredError:
                errors["base"] = "controller_already_configured"
            except ControllerUsedByYamlError:
                errors["base"] = "controller_used_by_yaml"
            except ValueError:
                errors["base"] = "invalid_profile_or_controller"
            else:
                req_type = user_input.get("controller_type", "auto")
                if req_type == "auto":
                    ctrl_type = detect_controller_type(self.hass, topic)
                    if ctrl_type is None:
                        all_disc = await async_discover_ir_controllers(self.hass)
                        ctrl_type = (all_disc.get(topic) or {}).get("controller_type")
                    if ctrl_type is None:
                        errors["base"] = "controller_type_unknown"
                elif req_type in (CONTROLLER_TYPE_ZS06, CONTROLLER_TYPE_EASYIOT):
                    ctrl_type = req_type
                else:
                    ctrl_type = None
                    errors["base"] = "invalid_profile_or_controller"
                if not errors:
                    self._controller_type = ctrl_type
                    self._setup_mode = user_input.get("setup_mode", "match")
                    self._hub = {
                        "controller_data": topic,
                        "controller_type": ctrl_type,
                        "setup_mode": self._setup_mode,
                    }
                    self._pending_capture = {"controller_data": topic}
                    self._capture = {"controller_data": topic}
                    if ctrl_type == CONTROLLER_TYPE_EASYIOT and self._setup_mode == "match":
                        return await self.async_step_climate_capture()
                    return await self.async_step_climate_brand()
            return self.async_show_form(
                step_id="climate",
                data_schema=hub_schema(self.hass, current),
                errors=errors,
            )

        if user_input is not None:
            current = {**current, **user_input}
            req_type = user_input.get("controller_type")
            if req_type in (CONTROLLER_TYPE_ZS06, CONTROLLER_TYPE_EASYIOT):
                self._controller_type = req_type
                self._hub = {"controller_type": req_type}
                return await self.async_step_climate_controller()
            errors["base"] = "invalid_profile_or_controller"

        return self.async_show_form(
            step_id="climate",
            data_schema=controller_type_schema(current),
            errors=errors,
        )

    async def async_step_climate_controller(self, user_input=None):
        """Select a Zigbee2MQTT IR controller filtered by the chosen hardware type."""
        ctrl_type = getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06)
        all_discovered = await async_discover_ir_controllers(self.hass)
        matching = {
            topic: info
            for topic, info in all_discovered.items()
            if info.get("controller_type") == ctrl_type
        }
        current = dict(getattr(self, "_hub", {}))
        errors = {}
        if user_input is not None:
            current = {**current, **user_input}
            try:
                topic = validate_controller(self.hass, user_input["controller_data"])
            except ControllerAlreadyConfiguredError:
                errors["base"] = "controller_already_configured"
            except ControllerUsedByYamlError:
                errors["base"] = "controller_used_by_yaml"
            except ValueError:
                errors["base"] = "invalid_profile_or_controller"
            else:
                self._controller_type = ctrl_type
                self._setup_mode = user_input.get("setup_mode", "match")
                self._hub = {
                    "controller_data": topic,
                    "controller_type": ctrl_type,
                    "setup_mode": self._setup_mode,
                }
                self._pending_capture = {"controller_data": topic}
                self._capture = {"controller_data": topic}
                if ctrl_type == CONTROLLER_TYPE_EASYIOT and self._setup_mode == "match":
                    return await self.async_step_climate_capture()
                return await self.async_step_climate_brand()

        controller_label = (
            "Easyiot ZB-IR01" if ctrl_type == CONTROLLER_TYPE_EASYIOT else "UFO-R4Z / ZS06"
        )
        return self.async_show_form(
            step_id="climate_controller",
            data_schema=hub_schema(
                self.hass, current, discovered=matching, controller_type=ctrl_type
            ),
            errors=errors,
            description_placeholders={
                "controller_label": controller_label,
                "found_count": str(len(matching)),
            },
        )

    def _warm_brand_cache(self, brand):
        if callable(getattr(self.hass, "async_create_task", None)):
            async def _warm_brand(target_brand=brand):
                try:
                    await self.hass.async_add_executor_job(warm_manufacturer_match_cache, target_brand)
                except Exception:
                    pass
            self.hass.async_create_task(_warm_brand())

    async def async_step_climate_brand(self, user_input=None):
        """Select air-conditioner brand for either UFO-R4Z or ZB-IR01."""
        ctrl_type = getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06)
        if ctrl_type == CONTROLLER_TYPE_EASYIOT:
            brands = await self.hass.async_add_executor_job(list_easyiot_brands)
        else:
            catalog = await self.hass.async_add_executor_job(bundled_catalog)
            brands = sorted({item["manufacturer"] for item in catalog})

        if user_input is not None:
            self._manufacturer = user_input["manufacturer"]
            if getattr(self, "_setup_mode", "match") == "manual":
                self._matched_kfid = None
                self._matched_entries = ()
                self._matched_candidates = ()
                self._shortlisted_codes = ()
                self._capture_timings = ()
                self._match_status = "manual"
                self._top_match_summary = "manual"
                return await self.async_step_climate_code()
            self._warm_brand_cache(self._manufacturer)
            return await self.async_step_climate_capture()

        return self.async_show_form(
            step_id="climate_brand",
            data_schema=brand_schema(brands, getattr(self, "_manufacturer", None)),
        )

    def _supports_progress(self):
        return (
            callable(getattr(self, "async_show_progress", None))
            and callable(getattr(self, "async_show_progress_done", None))
            and callable(getattr(self.hass, "async_create_task", None))
            and getattr(self, "flow_id", None) is not None
        )

    def _commit_match_result(self, capture_data, timings_list, result, catalog):
        self._capture = capture_data
        self._capture_timings = list(timings_list)
        self._matched_candidates = result["candidates"]
        self._shortlisted_codes = [item["device_code"] for item in result["candidates"]]
        self._match_status = result["status"]
        self._top_match_summary = _format_top_match_summary(result, catalog)

    def _commit_easyiot_match(self, topic, result):
        self._capture = {"controller_data": topic}
        self._matched_kfid = result["kfid_hex"]
        self._matched_entries = tuple(result.get("matches") or ())
        if self._matched_entries:
            self._manufacturer = self._matched_entries[0]["brand"]
            self._match_status = "matched"
            self._top_match_summary = f"★ {result['code']} ({result['kfid_hex']}) — {self._manufacturer}"
        else:
            if not getattr(self, "_manufacturer", None):
                self._manufacturer = "Custom / Unlisted"
            self._match_status = "unlisted"
            self._top_match_summary = f"★ {result['code']} ({result['kfid_hex']}) — Custom / Unlisted"

    async def async_step_climate_capture(self, user_input=None):
        """Use guided physical remote captures to rank matching library codes."""
        if getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06) == CONTROLLER_TYPE_EASYIOT:
            current = getattr(self, "_pending_capture", getattr(self, "_capture", {}))
            errors = {}
            if user_input is None and getattr(self, "_easyiot_match_error", None):
                errors["base"] = self._easyiot_match_error
                self._easyiot_match_error = None
            if user_input is not None:
                if user_input.get("action") == "manual":
                    self._setup_mode = "manual"
                    return await self.async_step_climate_brand()
                try:
                    topic = validate_controller(self.hass, user_input["controller_data"])
                except ControllerAlreadyConfiguredError:
                    errors["base"] = "controller_already_configured"
                except ControllerUsedByYamlError:
                    errors["base"] = "controller_used_by_yaml"
                except ValueError:
                    errors["base"] = "invalid_profile_or_controller"
                else:
                    pending = {"controller_data": topic, "action": user_input.get("action", "match")}
                    self._pending_capture = pending
                    self._capture = {"controller_data": topic}
                    if self._supports_progress():
                        self._easyiot_match_task = None
                        self._easyiot_match_error = None
                        self._easyiot_match_result = None
                        return await self.async_step_climate_capture_wait()
                    try:
                        res = await async_match_ac(self.hass, topic)
                    except HomeAssistantError as err:
                        _LOGGER.warning("Easyiot ZB-IR01 matching failed on %s: %s", topic, err)
                        errors["base"] = "easyiot_match_failed"
                    except (TimeoutError, OSError, ValueError) as err:
                        _LOGGER.warning("Easyiot ZB-IR01 matching failed on %s: %s", topic, err)
                        errors["base"] = "capture_failed"
                    else:
                        self._commit_easyiot_match(topic, res)
                        return await self.async_step_climate_code()
            return self.async_show_form(
                step_id="climate_capture",
                data_schema=easyiot_capture_schema(current),
                errors=errors,
                description_placeholders={"manufacturer": getattr(self, "_manufacturer", "ZB-IR01")},
            )

        current = getattr(self, "_pending_capture", getattr(self, "_capture", {}))
        errors = {}
        if user_input is None and getattr(self, "_step1_error", None):
            errors["base"] = self._step1_error
            self._step1_error = None
        if user_input is not None:
            try:
                topic = validate_controller(self.hass, user_input["controller_data"])
            except ControllerAlreadyConfiguredError:
                errors["base"] = "controller_already_configured"
            except ControllerUsedByYamlError:
                errors["base"] = "controller_used_by_yaml"
            except ValueError:
                errors["base"] = "invalid_profile_or_controller"
            else:
                pending = {**user_input, "controller_data": topic}
                self._pending_capture = pending
                if self._supports_progress():
                    self._step1_capture_task = None
                    self._step1_match_task = None
                    self._step1_error = None
                    self._pending_timings1 = None
                    self._pending_result1 = None
                    self._pending_catalog1 = None
                    return await self.async_step_climate_capture_wait()
                try:
                    raw = await capture_profile(self.hass, {"tx_enabled": False}, topic)
                    timings = signed_timings(raw["timings"])
                    result = await self._match_with_brand_fallback(timings)
                    catalog = await self.hass.async_add_executor_job(bundled_catalog)
                except (HomeAssistantError, ValueError, OSError, TimeoutError) as err:
                    _LOGGER.warning(
                        "SmartIR %s capture/match failed on %s: %s",
                        getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06),
                        topic,
                        str(err) or type(err).__name__,
                    )
                    errors["base"] = "capture_failed"
                else:
                    self._commit_match_result(pending, [timings], result, catalog)
                    return await self.async_step_climate_capture_second()
        return self.async_show_form(
            step_id="climate_capture", data_schema=capture_schema(current), errors=errors,
            description_placeholders={"manufacturer": self._manufacturer})

    async def async_step_climate_capture_wait(self, user_input=None):
        """Show live progress for remote capture and matching."""
        if getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06) == CONTROLLER_TYPE_EASYIOT:
            match_task = getattr(self, "_easyiot_match_task", None)
            if match_task is None:
                topic = self._pending_capture["controller_data"]

                async def _run_easyiot_match():
                    try:
                        self._easyiot_match_result = await async_match_ac(self.hass, topic)
                    except HomeAssistantError as err:
                        _LOGGER.warning("Easyiot ZB-IR01 matching failed on %s: %s", topic, err)
                        self._easyiot_match_error = "easyiot_match_failed"
                    except (TimeoutError, OSError, ValueError) as err:
                        _LOGGER.warning("Easyiot ZB-IR01 matching failed on %s: %s", topic, err)
                        self._easyiot_match_error = "capture_failed"

                self._easyiot_match_task = self.hass.async_create_task(_run_easyiot_match())
                return self.async_show_progress(
                    step_id="climate_capture_wait",
                    progress_action="matching_easyiot",
                    progress_task=self._easyiot_match_task,
                    description_placeholders={"manufacturer": getattr(self, "_manufacturer", "ZB-IR01")},
                )
            if not match_task.done():
                return self.async_show_progress(
                    step_id="climate_capture_wait",
                    progress_action="matching_easyiot",
                    progress_task=match_task,
                    description_placeholders={"manufacturer": getattr(self, "_manufacturer", "ZB-IR01")},
                )
            self._easyiot_match_task = None
            if getattr(self, "_easyiot_match_error", None):
                return self.async_show_progress_done(next_step_id="climate_capture")
            self._commit_easyiot_match(self._pending_capture["controller_data"], self._easyiot_match_result)
            return self.async_show_progress_done(next_step_id="climate_code")
        capture_task = getattr(self, "_step1_capture_task", None)
        if capture_task is None:
            topic = self._pending_capture["controller_data"]

            async def _run_capture1():
                try:
                    raw = await capture_profile(self.hass, {"tx_enabled": False}, topic)
                    self._pending_timings1 = signed_timings(raw["timings"])
                except (HomeAssistantError, ValueError, OSError, TimeoutError) as err:
                    _LOGGER.warning(
                        "SmartIR %s step 1 capture failed on %s: %s",
                        getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06),
                        topic,
                        str(err) or type(err).__name__,
                    )
                    self._step1_error = "capture_failed"

            self._step1_capture_task = self.hass.async_create_task(_run_capture1())
            return self.async_show_progress(
                step_id="climate_capture_wait",
                progress_action="capturing_step1",
                progress_task=self._step1_capture_task,
                description_placeholders={"manufacturer": self._manufacturer},
            )
        if not capture_task.done():
            return self.async_show_progress(
                step_id="climate_capture_wait",
                progress_action="capturing_step1",
                progress_task=capture_task,
                description_placeholders={"manufacturer": self._manufacturer},
            )
        if getattr(self, "_step1_error", None):
            self._step1_capture_task = None
            self._step1_match_task = None
            return self.async_show_progress_done(next_step_id="climate_capture")

        timings1 = self._pending_timings1
        match_task = getattr(self, "_step1_match_task", None)
        if match_task is None:
            async def _run_match1():
                try:
                    self._pending_result1 = await self._match_with_brand_fallback(timings1)
                    self._pending_catalog1 = await self.hass.async_add_executor_job(bundled_catalog)
                except (HomeAssistantError, ValueError, OSError, TimeoutError) as err:
                    _LOGGER.warning(
                        "SmartIR %s step 1 match failed for %s: %s",
                        getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06),
                        self._manufacturer,
                        str(err) or type(err).__name__,
                    )
                    self._step1_error = "capture_failed"

            self._step1_match_task = self.hass.async_create_task(_run_match1())
            return self.async_show_progress(
                step_id="climate_capture_wait",
                progress_action="matching_step1",
                progress_task=self._step1_match_task,
                description_placeholders={
                    "manufacturer": self._manufacturer,
                    "pulses": str(len(timings1)),
                },
            )
        if not match_task.done():
            return self.async_show_progress(
                step_id="climate_capture_wait",
                progress_action="matching_step1",
                progress_task=match_task,
                description_placeholders={
                    "manufacturer": self._manufacturer,
                    "pulses": str(len(timings1)),
                },
            )
        self._step1_capture_task = None
        self._step1_match_task = None
        if getattr(self, "_step1_error", None):
            return self.async_show_progress_done(next_step_id="climate_capture")
        self._commit_match_result(self._pending_capture, [timings1], self._pending_result1, self._pending_catalog1)
        return self.async_show_progress_done(next_step_id="climate_capture_second")

    async def _match_with_brand_fallback(self, *frames):
        first = frames[0]
        extra = list(frames[1:])
        self._brand_switched_from = None
        result = await self.hass.async_add_executor_job(
            partial(match_bundled_manufacturer, self._manufacturer, first, limit=5, extra_timings_us=extra))
        detected = result.get("detected_brand")
        if result["status"] == "unknown" and detected and detected.strip().lower() != self._manufacturer.strip().lower():
            catalog = await self.hass.async_add_executor_job(bundled_catalog)
            if any(item["manufacturer"].strip().lower() == detected.strip().lower() for item in catalog):
                fallback = await self.hass.async_add_executor_job(
                    partial(match_bundled_manufacturer, detected, first, limit=5, extra_timings_us=extra))
                if fallback["candidates"]:
                    self._brand_switched_from = self._manufacturer
                    self._manufacturer = detected
                    return fallback
        return result

    async def async_step_climate_capture_second(self, user_input=None):
        """Optionally capture a Temp+ press to confirm temperature-bit encoding."""
        errors = {}
        first_timings = getattr(self, "_capture_timings", [()])[0]
        if user_input is None and getattr(self, "_step2_error", None):
            errors["base"] = self._step2_error
            self._step2_error = None
        if user_input is not None:
            action = user_input["action"]
            if action == "retry":
                return await self.async_step_climate_capture()
            if action == "continue":
                return await self.async_step_climate_code()
            if self._supports_progress():
                self._step2_capture_task = None
                self._step2_match_task = None
                self._step2_error = None
                self._pending_timings2 = None
                self._pending_result2 = None
                self._pending_catalog2 = None
                return await self.async_step_climate_capture_second_wait()
            try:
                raw2 = await capture_profile(
                    self.hass, {"tx_enabled": False}, self._capture["controller_data"])
                timings2 = signed_timings(raw2["timings"])
                result = await self._match_with_brand_fallback(first_timings, timings2)
                catalog = await self.hass.async_add_executor_job(bundled_catalog)
            except (HomeAssistantError, ValueError, OSError, TimeoutError) as err:
                _LOGGER.warning(
                    "SmartIR %s step 2 capture/match failed on %s: %s",
                    getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06),
                    self._capture["controller_data"],
                    str(err) or type(err).__name__,
                )
                errors["base"] = "capture_failed"
            else:
                self._commit_match_result(self._capture, [first_timings, timings2], result, catalog)
                return await self.async_step_climate_code()
        switched = getattr(self, "_brand_switched_from", None)
        brand_note = f" ({switched} → {self._manufacturer})" if switched else ""
        return self.async_show_form(
            step_id="climate_capture_second",
            data_schema=capture_second_schema(),
            errors=errors,
            description_placeholders={
                "manufacturer": self._manufacturer,
                "pulses": str(len(first_timings)),
                "first_status": getattr(self, "_match_status", "unknown"),
                "first_match_count": str(len(getattr(self, "_matched_candidates", ()))),
                "top_match": getattr(self, "_top_match_summary", "0"),
                "brand_note": brand_note,
            })

    async def async_step_climate_capture_second_wait(self, user_input=None):
        """Show 2-phase live progress for step 2 Temp+ capture and matching."""
        capture_task = getattr(self, "_step2_capture_task", None)
        if capture_task is None:
            topic = self._capture["controller_data"]

            async def _run_capture2():
                try:
                    raw2 = await capture_profile(self.hass, {"tx_enabled": False}, topic)
                    self._pending_timings2 = signed_timings(raw2["timings"])
                except (HomeAssistantError, ValueError, OSError, TimeoutError) as err:
                    _LOGGER.warning(
                        "SmartIR %s step 2 capture failed on %s: %s",
                        getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06),
                        topic,
                        str(err) or type(err).__name__,
                    )
                    self._step2_error = "capture_failed"

            self._step2_capture_task = self.hass.async_create_task(_run_capture2())
            return self.async_show_progress(
                step_id="climate_capture_second_wait",
                progress_action="capturing_step2",
                progress_task=self._step2_capture_task,
                description_placeholders={"manufacturer": self._manufacturer},
            )
        if not capture_task.done():
            return self.async_show_progress(
                step_id="climate_capture_second_wait",
                progress_action="capturing_step2",
                progress_task=capture_task,
                description_placeholders={"manufacturer": self._manufacturer},
            )
        if getattr(self, "_step2_error", None):
            self._step2_capture_task = None
            self._step2_match_task = None
            return self.async_show_progress_done(next_step_id="climate_capture_second")

        first_timings = getattr(self, "_capture_timings", [()])[0]
        timings2 = self._pending_timings2
        match_task = getattr(self, "_step2_match_task", None)
        if match_task is None:
            async def _run_match2():
                try:
                    self._pending_result2 = await self._match_with_brand_fallback(first_timings, timings2)
                    self._pending_catalog2 = await self.hass.async_add_executor_job(bundled_catalog)
                except (HomeAssistantError, ValueError, OSError, TimeoutError) as err:
                    _LOGGER.warning(
                        "SmartIR %s step 2 match failed for %s: %s",
                        getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06),
                        self._manufacturer,
                        str(err) or type(err).__name__,
                    )
                    self._step2_error = "capture_failed"

            self._step2_match_task = self.hass.async_create_task(_run_match2())
            return self.async_show_progress(
                step_id="climate_capture_second_wait",
                progress_action="matching_step2",
                progress_task=self._step2_match_task,
                description_placeholders={
                    "manufacturer": self._manufacturer,
                    "pulses": str(len(timings2)),
                },
            )
        if not match_task.done():
            return self.async_show_progress(
                step_id="climate_capture_second_wait",
                progress_action="matching_step2",
                progress_task=match_task,
                description_placeholders={
                    "manufacturer": self._manufacturer,
                    "pulses": str(len(timings2)),
                },
            )
        self._step2_capture_task = None
        self._step2_match_task = None
        if getattr(self, "_step2_error", None):
            return self.async_show_progress_done(next_step_id="climate_capture_second")
        self._commit_match_result(self._capture, [first_timings, timings2], self._pending_result2, self._pending_catalog2)
        return self.async_show_progress_done(next_step_id="climate_code")

    async def async_step_climate_code(self, user_input=None):
        if getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06) == CONTROLLER_TYPE_EASYIOT:
            capture = getattr(self, "_capture", {})
            matched_kfid = getattr(self, "_matched_kfid", None)
            matched_entries = getattr(self, "_matched_entries", ())
            mfr = getattr(self, "_manufacturer", "")
            if user_input is not None:
                kfid_hex = normalize_kfid_hex(str(user_input["device_code"]))
                matches = await self.hass.async_add_executor_job(lookup_kfid, kfid_hex)
                brand = mfr
                if matches and (
                    not brand
                    or brand == "Custom / Unlisted"
                    or not any(m["brand"].casefold() == brand.casefold() for m in matches)
                ):
                    brand = matches[0]["brand"]
                self._manufacturer = brand or "Easyiot"
                self._climate = {
                    "controller_type": CONTROLLER_TYPE_EASYIOT,
                    "device_code": EASYIOT_CLIMATE_DEVICE_CODE,
                    "model": kfid_hex,
                    "manufacturer": self._manufacturer,
                    "feedback_mode": "native",
                    "feedback": True,
                    "delay": 0.5,
                    "name": f"SmartIR {self._manufacturer}".strip(),
                }
                if capture.get("controller_data"):
                    self._climate["controller_data"] = capture["controller_data"]
                self._easyiot_tested_key = None
                self._tested_label = ""
                return await self.async_step_climate_review()
            schema = await self.hass.async_add_executor_job(
                easyiot_code_schema, mfr, matched_kfid, matched_entries
            )
            return self.async_show_form(
                step_id="climate_code",
                data_schema=schema,
                description_placeholders={
                    "manufacturer": mfr or "ZB-IR01",
                    "matching": getattr(self, "_match_status", "manual"),
                    "matched_count": str(1 if matched_kfid else 0),
                    "captures": "1" if matched_kfid else "0",
                    "pulses": "ZB-IR01",
                    "top_match": getattr(self, "_top_match_summary", "0"),
                },
            )

        catalog = await self.hass.async_add_executor_job(bundled_catalog)
        capture = getattr(self, "_capture", {})
        if user_input is not None:
            self._climate = {"device_code": user_input["device_code"]}
            if capture.get("controller_data"):
                self._climate["controller_data"] = capture["controller_data"]
            self._remote_model = capture.get("remote_model")
            return await self.async_step_climate_review()
        matched = getattr(self, "_matched_candidates", None) or getattr(self, "_shortlisted_codes", ())
        captures = getattr(self, "_capture_timings", ())
        return self.async_show_form(
            step_id="climate_code",
            data_schema=code_schema(catalog, self._manufacturer, matched),
            description_placeholders={
                "manufacturer": self._manufacturer,
                "matching": getattr(self, "_match_status", "unknown"),
                "matched_count": str(len(matched)),
                "captures": str(len(captures)),
                "pulses": ", ".join(str(len(item)) for item in captures) or "0",
                "top_match": getattr(self, "_top_match_summary", "0"),
            })

    async def async_step_climate_review(self, user_input=None):
        if getattr(self, "_controller_type", CONTROLLER_TYPE_ZS06) == CONTROLLER_TYPE_EASYIOT:
            current = getattr(self, "_climate", {})
            errors = {}
            tested = getattr(self, "_tested_label", "")
            values = current
            if user_input is not None:
                values = {**current, **user_input}
                action = values.get("action", "save")
                if action == "change_code":
                    self._climate = {k: v for k, v in values.items() if k != "action"}
                    return await self.async_step_climate_code()
                try:
                    await validate_easyiot_climate(self.hass, values)
                except ControllerAlreadyConfiguredError:
                    errors["base"] = "controller_already_configured"
                except ControllerUsedByYamlError:
                    errors["base"] = "controller_used_by_yaml"
                except (ValueError, OSError):
                    errors["base"] = "invalid_profile_or_controller"
                else:
                    if action.startswith("test_"):
                        pair = (values["controller_data"], values["model"])
                        already_init = getattr(self, "_easyiot_tested_key", None) == pair
                        try:
                            tested = await async_test_ac_command(
                                self.hass,
                                values["controller_data"],
                                values["model"],
                                action,
                                delay=values.get("delay", 0.5),
                                already_initialized=already_init,
                            )
                        except (HomeAssistantError, ValueError, OSError, TimeoutError):
                            errors["base"] = "test_failed"
                        else:
                            self._easyiot_tested_key = pair
                            self._tested_label = tested
                            self._climate = {k: v for k, v in values.items() if k != "action"}
                    else:
                        return await self._create_climate(values)
            return self.async_show_form(
                step_id="climate_review",
                data_schema=easyiot_review_schema(values),
                errors=errors,
                description_placeholders={"tested": tested},
            )

        current = getattr(self, "_climate", {})
        errors = {}
        tested = getattr(self, "_tested_label", "")
        values = current
        if user_input is not None:
            values = {**current, **user_input}
            if "feedback_mode" in user_input and "feedback" not in user_input:
                values["feedback"] = user_input["feedback_mode"] != "off"
            try:
                await validate_climate(self.hass, values)
            except ControllerAlreadyConfiguredError:
                errors["base"] = "controller_already_configured"
            except ControllerUsedByYamlError:
                errors["base"] = "controller_used_by_yaml"
            except (ValueError, OSError):
                errors["base"] = "invalid_profile_or_controller"
            else:
                action = values["action"]
                if action.startswith("test_"):
                    try:
                        tested, state = await test_profile_tx(self.hass, values)
                    except (HomeAssistantError, ValueError, OSError):
                        errors["base"] = "test_failed"
                    else:
                        self._climate = {key: value for key, value in values.items() if key != "action"}
                        self._tested_label, self._tested_state = tested, state
                        self._tested_topic = values["controller_data"]
                        self._reference_signal = self._holdout_signal = None
                elif action == "capture_reference":
                    if not self._has_tested_topic(values):
                        errors["base"] = "test_required"
                    else:
                        try:
                            self._reference_signal = await self._capture_for_code(values)
                        except (HomeAssistantError, ValueError, OSError, TimeoutError):
                            errors["base"] = "capture_failed"
                        else:
                            self._holdout_signal = None
                            self._climate = {key: value for key, value in values.items() if key != "action"}
                            tested = f"{self._tested_label}: reference captured; press the same remote state once more."
                elif action == "capture_holdout":
                    if not self._has_tested_topic(values) or not getattr(self, "_reference_signal", None):
                        errors["base"] = "test_required"
                    else:
                        try:
                            holdout = await self._capture_for_code(values)
                            result = await self.hass.async_add_executor_job(
                                verify_labeled_holdout, self._tested_state, self._reference_signal, holdout)
                            if result["status"] != "matched":
                                raise ValueError("holdout did not match")
                        except (HomeAssistantError, ValueError, OSError, TimeoutError):
                            errors["base"] = "holdout_failed"
                        else:
                            self._holdout_signal = holdout
                            self._climate = {key: value for key, value in values.items() if key != "action"}
                            tested = f"{self._tested_label}: verified by two remote captures; save to create overlay."
                elif getattr(self, "_holdout_signal", None):
                    try:
                        await self.hass.async_add_executor_job(
                            write_verified_overlay, self.hass.config.config_dir, values["device_code"],
                            self._tested_state, self._reference_signal, getattr(self, "_remote_model", None),
                            self._holdout_signal)
                    except (ValueError, OSError):
                        errors["base"] = "overlay_failed"
                    else:
                        return await self._create_climate(values)
                else:
                    return await self._create_climate(values)
        return self.async_show_form(step_id="climate_review", data_schema=review_schema(values),
                                    errors=errors, description_placeholders={"tested": tested})

    def _has_tested_topic(self, values):
        return (getattr(self, "_tested_state", None) is not None
                and getattr(self, "_tested_topic", None) == values["controller_data"])

    async def _capture_for_code(self, values):
        profile = await self.hass.async_add_executor_job(
            load_profile, self.hass.config.config_dir, values["device_code"])
        return await capture_profile(self.hass, profile, values["controller_data"])

    async def _create_climate(self, values):
        values = {key: value for key, value in values.items() if key != "action"}
        errors = {}
        is_easyiot = (
            values.get("controller_type") == CONTROLLER_TYPE_EASYIOT
            or getattr(self, "_controller_type", None) == CONTROLLER_TYPE_EASYIOT
        )
        try:
            if is_easyiot:
                await validate_easyiot_climate(self.hass, values)
            else:
                await validate_climate(self.hass, values)
        except ControllerAlreadyConfiguredError:
            errors["base"] = "controller_already_configured"
        except ControllerUsedByYamlError:
            errors["base"] = "controller_used_by_yaml"
        except (ValueError, OSError):
            errors["base"] = "invalid_profile_or_controller"
        else:
            await self.async_set_unique_id(values["controller_data"])
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=values["name"], data={"kind": "climate", **values})
        schema = easyiot_review_schema(values) if is_easyiot else review_schema(values)
        return self.async_show_form(step_id="climate_review", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return SmartIROptionsFlowHandler()


class SmartIROptionsFlowHandler(config_entries.OptionsFlow):
    def _current_entry(self):
        entry = getattr(self, "config_entry", None)
        if entry is not None:
            return entry
        return self.hass.config_entries.async_get_entry(self.handler)

    async def async_step_init(self, user_input=None):
        entry = self._current_entry()
        current = {**entry.data, **entry.options}
        climate = entry.data.get("kind") == "climate"
        is_easyiot = climate and current.get("controller_type") == CONTROLLER_TYPE_EASYIOT
        if is_easyiot:
            errors = {}
            if user_input is not None:
                submitted = dict(user_input)
                try:
                    if normalize_base_topic(submitted["controller_data"]) != entry.data["controller_data"]:
                        raise ValueError("controller identity cannot change")
                    if current.get("manufacturer") and "manufacturer" not in submitted:
                        submitted["manufacturer"] = current["manufacturer"]
                    await validate_easyiot_climate(self.hass, submitted, entry.entry_id)
                except ControllerAlreadyConfiguredError:
                    errors["base"] = "controller_already_configured"
                except ControllerUsedByYamlError:
                    errors["base"] = "controller_used_by_yaml"
                except (ValueError, OSError):
                    errors["base"] = "invalid_profile_or_controller"
                else:
                    return self.async_create_entry(title="", data=submitted)
            schema = await self.hass.async_add_executor_job(easyiot_options_schema, current)
            return self.async_show_form(
                step_id="init",
                errors=errors,
                description_placeholders={"pause_status": ""},
                data_schema=schema,
            )

        active_ctrl = (
            self.hass.data.get("smartir_zs06", {}).get(current.get("controller_data"))
            if climate else None
        )
        is_paused = bool(active_ctrl and getattr(active_ctrl, "feedback_paused", False))
        errors = {}
        if user_input is not None:
            submitted = dict(user_input)
            resume_feedback = bool(submitted.pop("resume_feedback", False))
            try:
                if climate:
                    # Topic is the identity. Change it by removing/adding the climate entry.
                    if submitted["controller_data"] != entry.data["controller_data"]:
                        raise ValueError("controller identity cannot change")
                    await validate_climate(self.hass, submitted, entry.entry_id)
                    if resume_feedback and is_paused and not getattr(active_ctrl, "closed", False):
                        await active_ctrl.async_set_feedback_pause(False)
            except ControllerAlreadyConfiguredError:
                errors["base"] = "controller_already_configured"
            except ControllerUsedByYamlError:
                errors["base"] = "controller_used_by_yaml"
            except (ValueError, OSError):
                errors["base"] = "invalid_profile_or_controller"
            else:
                return self.async_create_entry(title="", data=submitted)
        pause_status = ""
        if is_paused:
            until = getattr(active_ctrl, "pause_until", None)
            started = getattr(active_ctrl, "pause_started_at", None)
            renewals = getattr(active_ctrl, "pause_renewals", 0)
            if renewals > 0:
                pause_status = (
                    f"IR controller is currently paused for external learning since {started or 'unknown'} "
                    f"(renewed {renewals} times; auto-resumes at {until or 'unknown'}). "
                    "If pause keeps returning, check or restart your external IR learning tool."
                )
            elif until:
                pause_status = f"IR controller is currently paused for external learning (auto-resumes at {until})."
            else:
                pause_status = "IR controller is currently paused for external learning."
        return self.async_show_form(
            step_id="init",
            errors=errors,
            description_placeholders={"pause_status": pause_status},
            data_schema=(
                climate_schema(current, is_paused=is_paused) if climate else updater_schema(current)
            ),
        )
