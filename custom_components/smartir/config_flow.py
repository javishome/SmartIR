"""Keep the updater entry; add one UI-configured climate per IR controller."""
import asyncio
from functools import partial
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from . import DOMAIN, CONF_CHECK_UPDATES, CONF_UPDATE_BRANCH, DEFAULT_BRANCH, UPDATE_BRANCHES
from .ir_profile import (bundled_catalog, load_profile, match_bundled_manufacturer,
                         profile_test_reference, signed_timings, verify_labeled_holdout,
                         warm_manufacturer_match_cache, write_verified_overlay)
from .zs06 import ZS06Controller, validate_topic

try:
    from homeassistant.helpers import selector as ha_selector
except ImportError:
    ha_selector = None

FEEDBACK_MODE_LABELS = {
    "protocol": "Auto sync from remote (Recommended)",
    "verified": "Verified learned states only",
    "observe": "Observe / diagnostic only (no state change)",
    "off": "Off (HA control only)",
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
    options = list(FEEDBACK_MODE_LABELS)
    if include_candidate:
        options.append("candidate")
    labels = dict(FEEDBACK_MODE_LABELS)
    if include_candidate:
        labels["candidate"] = "Candidate (legacy diagnostic)"
    return _translated_select(options, labels, "feedback_mode")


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


def manufacturer_schema(catalog):
    return vol.Schema({vol.Required("manufacturer"): vol.In(sorted({item["manufacturer"] for item in catalog}))})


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
    if feedback_mode not in FEEDBACK_MODE_LABELS:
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
    topic = validate_topic(topic)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id != exclude and entry.data.get("kind") == "climate":
            other = {**entry.data, **entry.options}
            if other.get("controller_data") == topic:
                raise ValueError("controller already configured")
    return topic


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
        if user_input is not None and "device_code" in user_input:
            return await self._create_climate(user_input)
        catalog = await self.hass.async_add_executor_job(bundled_catalog)
        if user_input is not None:
            self._manufacturer = user_input["manufacturer"]
            if callable(getattr(self.hass, "async_create_task", None)):
                async def _warm_brand(brand=self._manufacturer):
                    try:
                        await self.hass.async_add_executor_job(warm_manufacturer_match_cache, brand)
                    except Exception:
                        pass
                self.hass.async_create_task(_warm_brand())
            return await self.async_step_climate_capture()
        return self.async_show_form(step_id="climate", data_schema=manufacturer_schema(catalog))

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

    async def async_step_climate_capture(self, user_input=None):
        """Use guided physical remote captures to rank matching library codes."""
        current = getattr(self, "_pending_capture", getattr(self, "_capture", {}))
        errors = {}
        if user_input is None and getattr(self, "_step1_error", None):
            errors["base"] = self._step1_error
            self._step1_error = None
        if user_input is not None:
            try:
                topic = validate_controller(self.hass, user_input["controller_data"])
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
                except (HomeAssistantError, ValueError, OSError, TimeoutError):
                    errors["base"] = "capture_failed"
                else:
                    self._commit_match_result(pending, [timings], result, catalog)
                    return await self.async_step_climate_capture_second()
        return self.async_show_form(
            step_id="climate_capture", data_schema=capture_schema(current), errors=errors,
            description_placeholders={"manufacturer": self._manufacturer})

    async def async_step_climate_capture_wait(self, user_input=None):
        """Show 2-phase live progress for step 1 IR capture and matching."""
        capture_task = getattr(self, "_step1_capture_task", None)
        if capture_task is None:
            topic = self._pending_capture["controller_data"]

            async def _run_capture1():
                try:
                    raw = await capture_profile(self.hass, {"tx_enabled": False}, topic)
                    self._pending_timings1 = signed_timings(raw["timings"])
                except (HomeAssistantError, ValueError, OSError, TimeoutError):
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
                except (HomeAssistantError, ValueError, OSError, TimeoutError):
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
            except (HomeAssistantError, ValueError, OSError, TimeoutError):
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
                except (HomeAssistantError, ValueError, OSError, TimeoutError):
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
                except (HomeAssistantError, ValueError, OSError, TimeoutError):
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
        try:
            await validate_climate(self.hass, values)
        except (ValueError, OSError):
            errors["base"] = "invalid_profile_or_controller"
        else:
            await self.async_set_unique_id(values["controller_data"])
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=values["name"], data={"kind": "climate", **values})
        return self.async_show_form(step_id="climate_review", data_schema=review_schema(values), errors=errors)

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
