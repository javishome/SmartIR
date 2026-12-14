"""Keep the updater entry; add one UI-configured climate per IR controller."""
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from . import DOMAIN, CONF_CHECK_UPDATES, CONF_UPDATE_BRANCH, DEFAULT_BRANCH, UPDATE_BRANCHES
from .ir_profile import (bundled_catalog, load_profile, match_bundled_manufacturer,
                         profile_test_reference, verify_labeled_holdout,
                         write_verified_overlay)
from .zs06 import ZS06Controller, validate_topic


def updater_schema(current):
    branch = current.get(CONF_UPDATE_BRANCH, DEFAULT_BRANCH)
    if branch not in UPDATE_BRANCHES:
        branch = DEFAULT_BRANCH
    return vol.Schema({
        vol.Optional(CONF_CHECK_UPDATES, default=current.get(CONF_CHECK_UPDATES, False)): bool,
        vol.Optional(CONF_UPDATE_BRANCH, default=branch): vol.In(UPDATE_BRANCHES),
    })


def climate_schema(current):
    feedback_mode = current.get("feedback_mode", "verified" if current.get("feedback") else "off")
    return vol.Schema({
        vol.Required("name", default=current.get("name", "SmartIR UFO-R4Z")): str,
        vol.Required("device_code", default=current.get("device_code", 90001)): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Required("controller_data", default=current.get("controller_data", "zigbee2mqtt/0xb0e8e8fffe3b0dc6")): str,
        vol.Optional("feedback", default=current.get("feedback", False)): bool,
        vol.Optional("feedback_mode", default=feedback_mode): vol.In(["off", "observe", "candidate", "verified"]),
        vol.Optional("tx_guard", default=current.get("tx_guard", 2.0)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("stop_wait", default=current.get("stop_wait", 0.5)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("rearm_delay", default=current.get("rearm_delay", 0.0)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("converter_auto_rearm", default=current.get("converter_auto_rearm", False)): bool,
    })


def manufacturer_schema(catalog):
    return vol.Schema({vol.Required("manufacturer"): vol.In(sorted({item["manufacturer"] for item in catalog}))})


def capture_schema(current):
    return vol.Schema({
        vol.Required("controller_data", default=current.get("controller_data", "zigbee2mqtt/0xb0e8e8fffe3b0dc6")): str,
        vol.Optional("remote_model", default=current.get("remote_model", "")): str,
    })


def code_schema(catalog, manufacturer, shortlisted=()):
    shortlisted = set(shortlisted)
    choices = {item["device_code"]: f'{item["device_code"]} — {", ".join(item["models"]) or item["manufacturer"]}'
               for item in catalog if item["manufacturer"] == manufacturer
               and (not shortlisted or item["device_code"] in shortlisted)}
    return vol.Schema({vol.Required("device_code"): vol.In(choices)})


def review_schema(current):
    feedback_mode = current.get("feedback_mode", "off")
    return vol.Schema({
        vol.Required("name", default=current.get("name", "SmartIR UFO-R4Z")): str,
        vol.Required("controller_data", default=current.get("controller_data", "zigbee2mqtt/0xb0e8e8fffe3b0dc6")): str,
        vol.Optional("feedback", default=current.get("feedback", False)): bool,
        vol.Optional("feedback_mode", default=feedback_mode): vol.In(["off", "observe", "candidate", "verified"]),
        vol.Optional("tx_guard", default=current.get("tx_guard", 2.0)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("stop_wait", default=current.get("stop_wait", 0.5)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("rearm_delay", default=current.get("rearm_delay", 0.0)): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional("converter_auto_rearm", default=current.get("converter_auto_rearm", False)): bool,
        vol.Required("action", default="save"): vol.In({
            "test_on": "Test a valid ON state",
            "test_lower": "Test the lowest temperature",
            "test_higher": "Test the highest temperature",
            "test_off": "Test OFF",
            "capture_reference": "Capture the remote once for the tested state",
            "capture_holdout": "Capture the same remote state a second time",
            "save": "Save climate",
        }),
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
    mode = values.get("feedback_mode", "off")
    if values.get("feedback") and mode == "off":  # v1 boolean migration
        mode = "verified"
    values["feedback_mode"] = mode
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
            return await self.async_step_climate_capture()
        return self.async_show_form(step_id="climate", data_schema=manufacturer_schema(catalog))

    async def async_step_climate_capture(self, user_input=None):
        """Use one unlabeled physical press only to narrow the selected brand."""
        current = getattr(self, "_capture", {})
        errors = {}
        if user_input is not None:
            try:
                topic = validate_controller(self.hass, user_input["controller_data"])
                raw = await capture_profile(self.hass, {"tx_enabled": False}, topic)
                result = await self.hass.async_add_executor_job(
                    match_bundled_manufacturer, self._manufacturer, raw["timings"])
            except (HomeAssistantError, ValueError, OSError, TimeoutError):
                errors["base"] = "capture_failed"
            else:
                self._capture = {**user_input, "controller_data": topic}
                self._shortlisted_codes = [item["device_code"] for item in result["candidates"]]
                self._match_status = result["status"]
                return await self.async_step_climate_code()
        return self.async_show_form(
            step_id="climate_capture", data_schema=capture_schema(current), errors=errors,
            description_placeholders={"manufacturer": self._manufacturer})

    async def async_step_climate_code(self, user_input=None):
        catalog = await self.hass.async_add_executor_job(bundled_catalog)
        if user_input is not None:
            self._climate = {"device_code": user_input["device_code"]}
            self._remote_model = getattr(self, "_capture", {}).get("remote_model")
            return await self.async_step_climate_review()
        return self.async_show_form(
            step_id="climate_code",
            data_schema=code_schema(catalog, self._manufacturer, getattr(self, "_shortlisted_codes", ())),
            description_placeholders={"manufacturer": self._manufacturer,
                                      "matching": getattr(self, "_match_status", "unknown")})

    async def async_step_climate_review(self, user_input=None):
        current = getattr(self, "_climate", {})
        errors = {}
        tested = getattr(self, "_tested_label", "")
        values = current
        if user_input is not None:
            values = {**current, **user_input}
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
        errors = {}
        if user_input is not None:
            try:
                if climate:
                    # Topic is the identity. Change it by removing/adding the climate entry.
                    if user_input["controller_data"] != entry.data["controller_data"]:
                        raise ValueError("controller identity cannot change")
                    await validate_climate(self.hass, user_input, entry.entry_id)
            except (ValueError, OSError):
                errors["base"] = "invalid_profile_or_controller"
            else:
                return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(step_id="init", errors=errors,
                                   data_schema=(climate_schema if climate else updater_schema)(current))
