#!/usr/bin/env python3
"""Stdlib-only offline verification suite for JAVIS SmartIR HACS bundle & fixes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from enum import IntFlag, StrEnum
import importlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from build_codes_bundle import verify_bundle


def _install_module(name: str, **attrs) -> ModuleType:
    mod = ModuleType(name)
    mod.__path__ = []
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    if "." in name:
        parent_name, attr = name.rsplit(".", 1)
        setattr(sys.modules[parent_name], attr, mod)
    return mod


def _install_stubs(
    *,
    options_flow_has_config_entry: bool = True,
    ha_version: str = "2026.11.0",
    has_event_state_changed_data: bool = True,
    fan_has_turn_on_off: bool = True,
):
    for key in list(sys.modules):
        if key == "custom_components" or key.startswith("custom_components."):
            del sys.modules[key]
        if key in ("aiofiles", "aiohttp", "packaging", "packaging.version", "requests", "voluptuous"):
            del sys.modules[key]
        if key == "homeassistant" or key.startswith("homeassistant."):
            del sys.modules[key]

    # Minimal stdlib stubs for third-party libraries
    class _AioFile:
        def __init__(self, path, mode):
            self._f = open(path, mode)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            self._f.close()

        async def read(self):
            return self._f.read()

        async def write(self, data):
            return self._f.write(data)

    _install_module("aiofiles", open=lambda path, mode="r": _AioFile(path, mode))

    class _FakeResp:
        def __init__(self, status=200, data=None):
            self.status = status
            self._data = data or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self, content_type=None):
            return self._data

        async def read(self):
            return json.dumps(self._data).encode("utf-8")

    class _FakeSession:
        next_response = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url):
            return _FakeSession.next_response or _FakeResp()

    _install_module("aiohttp", ClientSession=_FakeSession)
    _install_module("requests", get=lambda *a, **kw: None)

    class _Version:
        def __init__(self, value: str):
            parts = []
            for token in re.split(r"[.\-+]", str(value)):
                parts.append((0, int(token)) if token.isdigit() else (1, token))
            self._parts = tuple(parts)

        def __lt__(self, other):
            return self._parts < other._parts

        def __le__(self, other):
            return self._parts <= other._parts

        def __eq__(self, other):
            return self._parts == other._parts

    _install_module("packaging")
    _install_module("packaging.version", Version=_Version)

    class _Schema:
        def __init__(self, schema, extra=None):
            self.schema = schema
            self.extra = extra

        def extend(self, extra_schema):
            merged = dict(self.schema)
            merged.update(extra_schema)
            return _Schema(merged, extra=self.extra)

        def __call__(self, data):
            out = dict(data)
            for key, validator in self.schema.items():
                name = getattr(key, "schema", key)
                if name in out:
                    if callable(validator) and not isinstance(validator, dict):
                        out[name] = validator(out[name])
                elif getattr(key, "default", _MISSING) is not _MISSING:
                    dflt = key.default() if callable(key.default) else key.default
                    out[name] = dflt
                elif getattr(key, "required", False):
                    raise ValueError(f"Missing required field: {name}")
            return out

    _MISSING = object()

    class _Marker:
        def __init__(self, key, default=_MISSING, required=False):
            self.schema = key
            self.default = default
            self.required = required

        def __hash__(self):
            return hash(self.schema)

        def __eq__(self, other):
            return getattr(other, "schema", other) == self.schema

    def _all(*validators):
        def _run(val):
            for v in validators:
                val = v(val)
            return val
        return _run

    def _range(min=None, max=None):
        def _run(val):
            if min is not None and val < min:
                raise ValueError("below min")
            if max is not None and val > max:
                raise ValueError("above max")
            return val
        return _run

    def _in(choices):
        allowed = set(choices)

        def _run(val):
            if val not in allowed:
                raise ValueError(f"{val!r} not in {allowed}")
            return val
        return _run

    _install_module(
        "voluptuous",
        Schema=_Schema,
        Optional=lambda k, default=_MISSING: _Marker(k, default=default, required=False),
        Required=lambda k, default=_MISSING: _Marker(k, default=default, required=True),
        All=_all,
        Coerce=lambda t: lambda v: t(v),
        Range=_range,
        In=_in,
        ALLOW_EXTRA="ALLOW_EXTRA",
    )

    # Minimal Home Assistant stubs
    class Entity:
        entity_id = None

        def async_on_remove(self, cb):
            self.__dict__.setdefault("_removes", []).append(cb)

        async def async_added_to_hass(self):
            pass

        async def async_get_last_state(self):
            return None

        async def async_will_remove_from_hass(self):
            for cb in self.__dict__.pop("_removes", []):
                cb()

        def async_write_ha_state(self):
            self.writes = getattr(self, "writes", 0) + 1

    class RestoreEntity(Entity):
        pass

    class Flow:
        def __init_subclass__(cls, **kwargs):
            pass

        def async_show_form(self, **kwargs):
            return dict(type="form", **kwargs)

        def async_show_menu(self, **kwargs):
            return dict(type="menu", **kwargs)

        def async_create_entry(self, **kwargs):
            return dict(type="create_entry", **kwargs)

        def async_abort(self, **kwargs):
            return dict(type="abort", **kwargs)

        def _async_current_entries(self):
            return self.hass.config_entries.entries

        async def async_set_unique_id(self, unique_id):
            self.unique_id = unique_id

        def _abort_if_unique_id_configured(self):
            assert not any(e.unique_id == self.unique_id for e in self.hass.config_entries.entries)

    if options_flow_has_config_entry:
        class OptionsFlow(Flow):
            @property
            def config_entry(self):
                return self.hass.config_entries.async_get_known_entry(self.handler)
    else:
        class OptionsFlow(Flow):
            """HA 2024.10.x OptionsFlow has no config_entry property; uses handler lookup."""

    class Event:
        def __class_getitem__(cls, _):
            return cls

    class HAError(Exception):
        pass

    _install_module("homeassistant")
    _install_module("homeassistant.config_entries", ConfigFlow=Flow, OptionsFlow=OptionsFlow, ConfigEntry=object)
    core_attrs = {"callback": lambda fn: fn, "HomeAssistant": object, "Event": Event}
    if has_event_state_changed_data:
        core_attrs["EventStateChangedData"] = dict
    _install_module("homeassistant.core", **core_attrs)
    _install_module(
        "homeassistant.exceptions",
        HomeAssistantError=HAError,
        ConfigEntryError=HAError,
        ConfigEntryNotReady=HAError,
    )
    _install_module(
        "homeassistant.const",
        CONF_NAME="name",
        STATE_ON="on",
        STATE_OFF="off",
        STATE_UNKNOWN="unknown",
        STATE_UNAVAILABLE="unavailable",
        ATTR_TEMPERATURE="temperature",
        PRECISION_TENTHS=0.1,
        PRECISION_HALVES=0.5,
        PRECISION_WHOLE=1,
        ATTR_ENTITY_ID="entity_id",
        ATTR_FRIENDLY_NAME="friendly_name",
        __version__=ha_version,
        UnitOfTemperature=NS(CELSIUS="°C"),
        EVENT_HOMEASSISTANT_STOP="homeassistant_stop",
    )
    _install_module("homeassistant.helpers")
    _install_module("homeassistant.helpers.typing", ConfigType=dict)
    _install_module("homeassistant.helpers.restore_state", RestoreEntity=RestoreEntity)
    _install_module("homeassistant.helpers.event", async_track_state_change_event=lambda hass, entity, cb: (lambda: None))
    _install_module(
        "homeassistant.helpers.config_validation",
        string=str,
        boolean=lambda v: bool(v) if isinstance(v, bool) else (_ for _ in ()).throw(ValueError("expected bool")),
        positive_int=int,
        positive_float=float,
        entity_id=str,
    )
    _install_module("homeassistant.util")
    _install_module(
        "homeassistant.util.percentage",
        ordered_list_item_to_percentage=lambda lst, val: int((lst.index(val) + 1) * 100 / len(lst)),
        percentage_to_ordered_list_item=lambda lst, pct: lst[min(len(lst) - 1, max(0, round(pct * len(lst) / 100) - 1))],
    )

    _install_module("homeassistant.components")
    c_feats = IntFlag("ClimateEntityFeature", {"TURN_OFF": 1, "TURN_ON": 2, "TARGET_TEMPERATURE": 4, "FAN_MODE": 8, "SWING_MODE": 16})
    hvac_modes = StrEnum(
        "HVACMode",
        {"OFF": "off", "COOL": "cool", "HEAT": "heat", "AUTO": "auto", "HEAT_COOL": "heat_cool", "DRY": "dry", "FAN_ONLY": "fan_only"},
    )
    _install_module("homeassistant.components.climate", ClimateEntity=type("ClimateEntity", (Entity,), {}), PLATFORM_SCHEMA=_Schema({}))
    _install_module(
        "homeassistant.components.climate.const",
        ClimateEntityFeature=c_feats,
        HVACMode=hvac_modes,
        HVAC_MODES=[m.value for m in hvac_modes],
        ATTR_HVAC_MODE="hvac_mode",
    )

    fan_flags = {"SET_SPEED": 1, "DIRECTION": 8, "OSCILLATE": 16}
    if fan_has_turn_on_off:
        fan_flags["TURN_OFF"] = 2
        fan_flags["TURN_ON"] = 4
    f_feats = IntFlag("FanEntityFeature", fan_flags)
    _install_module(
        "homeassistant.components.fan",
        FanEntity=type("FanEntity", (Entity,), {}),
        FanEntityFeature=f_feats,
        PLATFORM_SCHEMA=_Schema({}),
        DIRECTION_REVERSE="reverse",
        DIRECTION_FORWARD="forward",
    )

    color_mode = StrEnum("ColorMode", {"UNKNOWN": "unknown", "ONOFF": "onoff", "BRIGHTNESS": "brightness", "COLOR_TEMP": "color_temp"})
    _install_module(
        "homeassistant.components.light",
        ATTR_BRIGHTNESS="brightness",
        ATTR_COLOR_TEMP_KELVIN="color_temp_kelvin",
        ColorMode=color_mode,
        LightEntity=type("LightEntity", (Entity,), {}),
        PLATFORM_SCHEMA=_Schema({}),
    )

    mp_feats = IntFlag(
        "MediaPlayerEntityFeature",
        {"TURN_OFF": 1, "TURN_ON": 2, "PREVIOUS_TRACK": 4, "NEXT_TRACK": 8, "VOLUME_STEP": 16, "VOLUME_MUTE": 32, "SELECT_SOURCE": 64, "PLAY_MEDIA": 128},
    )
    mp_types = StrEnum("MediaType", {"CHANNEL": "channel"})
    _install_module("homeassistant.components.media_player", MediaPlayerEntity=type("MediaPlayerEntity", (Entity,), {}), PLATFORM_SCHEMA=_Schema({}))
    _install_module("homeassistant.components.media_player.const", MediaPlayerEntityFeature=mp_feats, MediaType=mp_types)

    mqtt_mod = _install_module("homeassistant.components.mqtt")
    mqtt_mod.published = []
    mqtt_mod.subs = {}
    mqtt_mod.conn_cbs = []
    mqtt_mod.connected = True

    async def _async_subscribe(hass, topic, cb, qos=0):
        mqtt_mod.subs.setdefault(topic, []).append(cb)
        return lambda: mqtt_mod.subs[topic].remove(cb)

    async def _async_publish(hass, topic, payload, qos=0, retain=False):
        mqtt_mod.published.append((topic, json.loads(payload) if isinstance(payload, str) else payload))

    async def _async_wait_for_mqtt_client(hass):
        return True

    mqtt_mod.async_subscribe = _async_subscribe
    mqtt_mod.async_publish = _async_publish
    mqtt_mod.async_subscribe_connection_status = lambda hass, cb: (mqtt_mod.conn_cbs.append(cb) or (lambda: None))
    mqtt_mod.is_connected = lambda hass: mqtt_mod.connected
    mqtt_mod.async_wait_for_mqtt_client = _async_wait_for_mqtt_client

    return _FakeSession


class _FakeHass:
    def __init__(self, config_dir: Path, entries=None):
        self.data = {}
        self.config = NS(config_dir=str(config_dir), units=NS(temperature_unit="°C"))
        self.bus = NS(async_listen=lambda event, cb: (lambda: None))
        self.states = NS(get=lambda entity_id: None)
        self.service_calls = []
        self._services = {}
        self._schemas = {}
        self._entries = list(entries or [])
        self.config_entries = NS(
            entries=self._entries,
            async_entries=lambda domain=None: list(self._entries),
            async_get_entry=lambda eid: next((e for e in self._entries if e.entry_id == eid), None),
            async_get_known_entry=lambda eid: next(e for e in self._entries if e.entry_id == eid),
            async_forward_entry_setups=self._forward,
            async_unload_platforms=self._unload,
            async_reload=self._reload,
        )
        self.services = NS(
            async_register=self._register_service,
            has_service=lambda d, s: (d, s) in self._services,
            async_call=self._call_service,
        )

    async def _forward(self, entry, platforms):
        return True

    async def _unload(self, entry, platforms):
        return True

    async def _reload(self, entry_id):
        return True

    def _register_service(self, domain, service, handler, schema=None):
        self._services[(domain, service)] = handler
        self._schemas[(domain, service)] = schema

    async def _call_service(self, domain, service, data=None):
        self.service_calls.append((domain, service, dict(data or {})))
        handler = self._services.get((domain, service))
        if handler is not None:
            schema = self._schemas.get((domain, service))
            validated = schema(data or {}) if schema is not None else dict(data or {})
            await handler(NS(data=validated))

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _key_shape(obj):
    if isinstance(obj, dict):
        return {k: _key_shape(v) for k, v in obj.items()}
    return type(obj).__name__


class SmartIRBundleTests(unittest.TestCase):
    def test_bundle_and_repo_hygiene(self):
        bundle_path = ROOT / "custom_components" / "smartir" / "codes_builtin.zip"
        counts = verify_bundle(bundle_path)
        self.assertEqual(counts, {"climate": 429, "fan": 23, "light": 8, "media_player": 59})

        for rel in (
            "README.md",
            "hacs.json",
            "bitbucket-pipelines.yml",
            ".github/workflows/validate.yml",
            ".github/workflows/release.yml",
            ".github/workflows/codeql.yml",
        ):
            self.assertTrue((ROOT / rel).is_file(), f"Missing {rel}")

        self.assertFalse((ROOT / "codes").exists())
        self.assertFalse((ROOT / "custom_components" / "translations").exists())
        self.assertFalse((ROOT / "custom_components" / "smartir" / "codes").exists())

        if (ROOT / ".git").exists() and shutil.which("git"):
            all_tracked = set(subprocess.check_output(["git", "-C", str(ROOT), "ls-files"], text=True).splitlines())
            deleted = set(subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "--deleted"], text=True).splitlines())
            untracked_non_ignored = {
                p for p in subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "--others", "--exclude-standard"], text=True).splitlines()
                if not (p.startswith("docs/") and p.lower().endswith(".pdf"))
            }
            committed = sorted(all_tracked - deleted)
            checked = sorted(set(committed) | untracked_non_ignored)
            forbidden = [
                p for p in checked
                if "__pycache__" in Path(p).parts
                or p.endswith((".pyc", ".pyo", ".DS_Store"))
                or p.startswith(("codes/", "docs/", "custom_components/translations/", "custom_components/smartir/codes/"))
                or (p.lower().endswith(".md") and p != "README.md")
            ]
            self.assertEqual(forbidden, [], f"Forbidden tracked files: {forbidden}")
            total_bytes = sum((ROOT / p).stat().st_size for p in checked if (ROOT / p).is_file())
        else:
            total_bytes = sum(
                p.stat().st_size for p in ROOT.rglob("*")
                if p.is_file()
                and ".git" not in p.parts
                and not p.parts[len(ROOT.parts)].startswith((".venv", "lab-runs", "g1-logs"))
            )
        self.assertLess(total_bytes, 15_000_000)

    def test_metadata_and_translations_sync(self):
        manifest = json.loads((ROOT / "custom_components" / "smartir" / "manifest.json").read_text(encoding="utf-8"))
        keys = list(manifest.keys())
        self.assertEqual(keys[:2], ["domain", "name"])
        self.assertEqual(keys[2:], sorted(keys[2:]))
        self.assertEqual(manifest["iot_class"], "local_push")
        self.assertIn("issue_tracker", manifest)
        self.assertNotIn("homeassistant", manifest)
        self.assertNotIn("updater", manifest)

        hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertEqual(hacs["homeassistant"], "2024.4.0")
        self.assertTrue(hacs["zip_release"])
        self.assertEqual(hacs["filename"], "smartir.zip")
        self.assertEqual(hacs["persistent_directory"], "codes")

        init_text = (ROOT / "custom_components" / "smartir" / "__init__.py").read_text(encoding="utf-8")
        m = re.search(r"^VERSION\s*=\s*['\"]([^'\"]+)['\"]", init_text, re.MULTILINE)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), manifest["version"])

        strings = json.loads((ROOT / "custom_components" / "smartir" / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((ROOT / "custom_components" / "smartir" / "translations" / "en.json").read_text(encoding="utf-8"))
        vi = json.loads((ROOT / "custom_components" / "smartir" / "translations" / "vi.json").read_text(encoding="utf-8"))
        self.assertEqual(_key_shape(strings), _key_shape(en))
        self.assertEqual(_key_shape(strings), _key_shape(vi))
        for doc in (strings, en, vi):
            self.assertEqual(
                set(doc["config"]["step"]["climate_review"]["data"]),
                {"name", "controller_data", "feedback_mode", "action"},
            )
            self.assertEqual(
                set(doc["selector"]["feedback_mode"]["options"]),
                {"protocol", "verified", "observe", "off", "candidate", "native"},
            )
            self.assertNotIn("feedback", doc["options"]["step"]["init"]["data"])

        services_text = (ROOT / "custom_components" / "smartir" / "services.yaml").read_text(encoding="utf-8")
        for needle in ("check_updates:", "update_component:", "set_feedback_pause:", "controller_data:", "paused:", "timeout:"):
            self.assertIn(needle, services_text)

    def test_codes_loader_and_ir_profile(self):
        _install_stubs()
        loader = importlib.import_module("custom_components.smartir.codes_loader")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        catalog = ir_profile.bundled_catalog()
        self.assertEqual(len(catalog), 392)
        for code in (1000, 1026, 1129, 1692, 1541, 3581):
            compiled = ir_profile.compile_broadlink_codebook(code)
            self.assertGreater(len(compiled["candidate_references"]), 0)
        chigo = json.loads(loader.load_codebook_text("climate", 3580))
        self.assertEqual(chigo["supportedController"], "Xiaomi")
        with self.assertRaises(ValueError):
            ir_profile.compile_broadlink_codebook(3580)

        for bad in ("../1000", "1000/bad", "climate/1000", 0, -1, True):
            with self.assertRaises(ValueError):
                loader.load_codebook_text("climate", bad)

        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "codes"
            (custom_dir / "climate").mkdir(parents=True)
            sample = json.loads(loader.load_codebook_text("climate", 1000))
            sample["manufacturer"] = "CustomOverrideBrand"
            sample["supportedModels"] = ["HC-TOOL-1"]
            (custom_dir / "climate" / "1000.json").write_text(json.dumps(sample), encoding="utf-8")
            (custom_dir / "climate" / "99901.json").write_text(json.dumps(sample), encoding="utf-8")

            merged = {item["device_code"]: item for item in loader.list_climate_catalog(custom_dir=custom_dir)}
            self.assertEqual(merged[1000]["manufacturer"], "CustomOverrideBrand")
            self.assertEqual(merged[99901]["models"], ("HC-TOOL-1",))
            loaded = json.loads(loader.load_codebook_text("climate", 99901, custom_dir=custom_dir))
            self.assertEqual(loaded["manufacturer"], "CustomOverrideBrand")

    def test_zs06_feedback_pause_lifecycle(self):
        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        HAError = sys.modules["homeassistant.exceptions"].HomeAssistantError
        zs06_mod = importlib.import_module("custom_components.smartir.zs06")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        async def scenario():
            hass = _FakeHass(ROOT)
            profile = ir_profile.compile_legacy_profile(str(ROOT), 1000)
            applied = []
            state_updates = []
            ctrl = zs06_mod.ZS06Controller(hass, "Zigbee2MQTT-ZS06", "RawTimings", "zigbee2mqtt/0xabc", 0)
            await ctrl.async_start(
                profile,
                lambda state, ts: applied.append((state, ts)),
                feedback=True,
                apply_matches=True,
                converter_auto_rearm=True,
                state_changed=lambda: state_updates.append(ctrl.feedback_paused),
            )
            await asyncio.sleep(0.02)
            mqtt_mod.published.clear()

            # Pause fails cleanly when controller is busy
            ctrl.busy = True
            with self.assertRaises(HAError):
                await ctrl.async_set_feedback_pause(True, timeout=60)
            self.assertFalse(ctrl.feedback_paused)
            ctrl.busy = False

            # Pause succeeds, disables auto_rearm + learn_ir_code, blocks RX/TX
            await ctrl.async_set_feedback_pause(True, timeout=60)
            self.assertTrue(ctrl.feedback_paused)
            self.assertIsNotNone(ctrl.pause_until)
            self.assertEqual(state_updates[-1], True)
            self.assertEqual(
                mqtt_mod.published,
                [
                    ("zigbee2mqtt/0xabc/set", {"auto_rearm_after_rx": "OFF"}),
                    ("zigbee2mqtt/0xabc/set", {"learn_ir_code": "OFF"}),
                ],
            )
            with self.assertRaises(HAError):
                await ctrl.send({"tx": profile["data"]["commands"]["off"]})
            with self.assertRaises(HAError):
                await ctrl.async_capture(timeout=5)

            # Incoming RX while paused is suppressed
            sample_timings = [9000, -4500, 560, -560, 560]
            during_pause_ms = int((time.time() + 0.05) * 1000)
            msg = NS(
                topic="zigbee2mqtt/0xabc",
                retain=False,
                payload=json.dumps(
                    {"learned_ir_timings": {"timings": sample_timings, "modulation": 38000, "timestamp": during_pause_ms}}
                ),
            )
            ctrl._receive(msg)
            self.assertEqual(ctrl.stats["paused_suppressed"], 1)
            self.assertEqual(applied, [])

            # Resume updates started timestamp, ignores frame from during pause, and schedules arm
            mqtt_mod.published.clear()
            await asyncio.sleep(0.06)
            await ctrl.async_set_feedback_pause(False)
            self.assertFalse(ctrl.feedback_paused)
            self.assertIsNone(ctrl.pause_until)
            self.assertEqual(state_updates[-1], False)
            await asyncio.sleep(0.02)
            self.assertIn(("zigbee2mqtt/0xabc/set", {"learn_ir_code": "ON"}), mqtt_mod.published)
            ctrl._receive(msg)  # stamp < ctrl.started -> stale
            self.assertEqual(ctrl.stats["stale"], 1)

            # Auto-resume timeout handler restores feedback cleanly
            await ctrl.async_set_feedback_pause(True, timeout=30)
            ctrl._cancel_pause_timer()
            ctrl._pause_timeout_due()
            await asyncio.sleep(0.02)
            self.assertFalse(ctrl.feedback_paused)
            await ctrl.async_close()

        asyncio.run(scenario())

    def test_options_flow_ha_2024_10_and_2026_11(self):
        for has_prop, ha_ver in ((True, "2026.11.0"), (False, "2024.10.4")):
            _install_stubs(options_flow_has_config_entry=has_prop, ha_version=ha_ver)
            cf = importlib.import_module("custom_components.smartir.config_flow")
            updater_entry = NS(
                entry_id="entry_upd",
                unique_id=None,
                data={"check_updates": False, "update_branch": "rc"},
                options={},
            )
            climate_entry = NS(
                entry_id="entry_cli",
                unique_id="zigbee2mqtt/0xabc",
                data={
                    "kind": "climate",
                    "name": "AC",
                    "device_code": 1000,
                    "controller_data": "zigbee2mqtt/0xabc",
                    "feedback_mode": "observe",
                },
                options={},
            )
            hass = _FakeHass(ROOT, entries=[updater_entry, climate_entry])

            async def run_flows():
                flow_upd = cf.SmartIRConfigFlow.async_get_options_flow(updater_entry)
                flow_upd.hass = hass
                flow_upd.handler = updater_entry.entry_id
                form_upd = await flow_upd.async_step_init()
                self.assertEqual(form_upd["type"], "form")
                res_upd = await flow_upd.async_step_init({"check_updates": False, "update_branch": "master"})
                self.assertEqual(res_upd["type"], "create_entry")

                flow_cli = cf.SmartIRConfigFlow.async_get_options_flow(climate_entry)
                flow_cli.hass = hass
                flow_cli.handler = climate_entry.entry_id
                form_cli = await flow_cli.async_step_init()
                self.assertEqual(form_cli["type"], "form")
                res_cli = await flow_cli.async_step_init(
                    {
                        "name": "AC",
                        "device_code": 1000,
                        "controller_data": "zigbee2mqtt/0xabc",
                        "feedback_mode": "observe",
                    }
                )
                self.assertEqual(res_cli["type"], "create_entry")

            asyncio.run(run_flows())

    def test_service_dispatch_and_platform_fixes(self):
        fake_session_cls = _install_stubs()
        HAError = sys.modules["homeassistant.exceptions"].HomeAssistantError
        smartir = importlib.import_module("custom_components.smartir")
        zs06_mod = importlib.import_module("custom_components.smartir.zs06")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        fan_mod = importlib.import_module("custom_components.smartir.fan")
        light_mod = importlib.import_module("custom_components.smartir.light")
        mp_mod = importlib.import_module("custom_components.smartir.media_player")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        ColorMode = sys.modules["homeassistant.components.light"].ColorMode
        MediaPlayerEntityFeature = sys.modules["homeassistant.components.media_player.const"].MediaPlayerEntityFeature

        async def scenario():
            hass = _FakeHass(ROOT)
            self.assertTrue(await smartir.async_setup(hass, {}))
            self.assertTrue(hass.services.has_service("smartir", "set_feedback_pause"))

            profile = ir_profile.compile_legacy_profile(str(ROOT), 1000)
            ctrl = zs06_mod.ZS06Controller(hass, "Zigbee2MQTT-ZS06", "RawTimings", "zigbee2mqtt/0x111", 0)
            await ctrl.async_start(profile, lambda *_: None, feedback=True)
            hass.data.setdefault("smartir_zs06_entities", {})["climate.test_ac"] = ctrl

            # Service dispatch by entity_id & controller_data
            await hass.services.async_call(
                "smartir", "set_feedback_pause", {"entity_id": "climate.test_ac", "paused": True, "timeout": 45}
            )
            self.assertTrue(ctrl.feedback_paused)
            await hass.services.async_call(
                "smartir", "set_feedback_pause", {"controller_data": "zigbee2mqtt/0x111", "paused": False}
            )
            self.assertFalse(ctrl.feedback_paused)

            # Error paths
            with self.assertRaises(HAError):
                await hass.services.async_call("smartir", "set_feedback_pause", {"paused": True})
            with self.assertRaises(HAError):
                await hass.services.async_call("smartir", "set_feedback_pause", {"entity_id": "climate.missing", "paused": True})
            ctrl2 = zs06_mod.ZS06Controller(hass, "Zigbee2MQTT-ZS06", "RawTimings", "zigbee2mqtt/0x222", 0)
            await ctrl2.async_start(profile, lambda *_: None, feedback=True)
            with self.assertRaises(HAError):
                await hass.services.async_call(
                    "smartir",
                    "set_feedback_pause",
                    {"entity_id": "climate.test_ac", "controller_data": "zigbee2mqtt/0x222", "paused": True},
                )
            await ctrl.async_close()
            await ctrl2.async_close()

            # _update uses persistent_notification service instead of hass.components
            fake_session_cls.next_response = _FakeRespUpdate(
                {"version": "2099.1.0", "updater": {"version": "2099.1.0", "releaseNotes": "New release"}}
            )
            await smartir._update(hass, "master", do_update=False, notify_if_latest=True)
            self.assertTrue(any(d == "persistent_notification" and s == "create" for d, s, _ in hass.service_calls))

            # Helper.load_device_json reads from codes_builtin.zip & falls back to downloader
            data = await smartir.Helper.load_device_json(hass, "climate", 1000)
            self.assertEqual(data["supportedController"], "Broadlink")
            downloaded_urls = []

            async def fake_downloader(url, dest):
                downloaded_urls.append(url)
                Path(dest).write_text(json.dumps({"manufacturer": "Fallback", "supportedModels": ["X"], "supportedController": "Broadlink", "commandsEncoding": "Base64", "commands": {}}), encoding="utf-8")

            with tempfile.TemporaryDirectory() as tmp:
                with patch.object(smartir, "COMPONENT_ABS_DIR", tmp), patch.object(smartir.Helper, "downloader", side_effect=fake_downloader):
                    fb = await smartir.Helper.load_device_json(hass, "fan", 998877)
                    self.assertEqual(fb["manufacturer"], "Fallback")
                    self.assertEqual(downloaded_urls, [smartir.CODES_BASE_URL + "fan/998877.json"])

            # Platform compatibility fixes
            mp_data = await smartir.Helper.load_device_json(hass, "media_player", 1000)
            mp_entity = mp_mod.SmartIRMediaPlayer(hass, {"name": "TV", "device_code": 1000, "controller_data": "1.2.3.4", "delay": 0.5, "mqtt": False, "device_class": "tv"}, mp_data)
            self.assertIsInstance(mp_entity.supported_features, MediaPlayerEntityFeature)

            light_entity = light_mod.SmartIRLight(
                hass,
                {"name": "Lamp", "device_code": 1, "controller_data": "1.2.3.4", "delay": 0.5},
                {"manufacturer": "X", "supportedModels": ["L1"], "supportedController": "MQTT", "commandsEncoding": "Base64", "brightness": [], "colorTemperature": [], "commands": {}},
            )
            self.assertIsInstance(light_entity.supported_color_modes, set)
            self.assertNotIn(ColorMode.UNKNOWN, light_entity.supported_color_modes)

            fan_data = await smartir.Helper.load_device_json(hass, "fan", 1000)
            fan_entity = fan_mod.SmartIRFan(hass, {"name": "Fan", "device_code": 1000, "controller_data": "zigbee2mqtt/fan", "delay": 0.5, "mqtt": True}, fan_data)
            sent = []
            fan_entity._controller = NS(send=lambda cmd: _collect(sent, cmd))
            await fan_entity.async_turn_on()
            self.assertEqual(len(sent), 1)

            # Verify climate_mod imported cleanly with helper
            self.assertTrue(callable(climate_mod.async_setup_platform))

        asyncio.run(scenario())

    def test_protocol_decoder_2step_flow_simplified_ui_and_half_degree(self):
        _install_stubs()
        HAError = sys.modules["homeassistant.exceptions"].HomeAssistantError
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        cf = importlib.import_module("custom_components.smartir.config_flow")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        ir_decoder = importlib.import_module("custom_components.smartir.ir_decoder")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        loader = importlib.import_module("custom_components.smartir.codes_loader")

        # 1. Protocol inference across codes_builtin.zip & manufacturer whitespace strip
        for code, expected in (
            (1026, {"Panasonic-Kaseikyo-27B"}),
            (1022, {"Panasonic-Kaseikyo-27B"}),
            (1688, {"MitsubishiHeavy-88"}),
            (1692, {"MitsubishiHeavy-88"}),
            (1100, {"Daikin-19B"}),
            (1064, {"LG-28"}),
            (1180, {"Gree-64"}),
            (1380, {"Midea-48"}),
            (1260, {"Toshiba-72"}),
        ):
            prof = ir_profile.compile_legacy_profile(str(ROOT), code)
            self.assertEqual(prof["protocols"], frozenset(expected), code)
        self.assertTrue(all(item["manufacturer"] == item["manufacturer"].strip() for item in loader.list_climate_catalog()))

        # 2. Simplified review_schema & OptionsFlow schema contracts
        rev_schema = cf.review_schema({})
        self.assertEqual(
            {getattr(k, "schema", k) for k in rev_schema.schema},
            {"name", "controller_data", "feedback_mode", "action"},
        )
        self.assertEqual(rev_schema({})["feedback_mode"], "protocol")
        with self.assertRaises(ValueError):
            rev_schema({"feedback_mode": "candidate"})

        opt_schema = cf.climate_schema({})
        opt_keys = {getattr(k, "schema", k) for k in opt_schema.schema}
        self.assertNotIn("feedback", opt_keys)
        self.assertTrue({"tx_guard", "stop_wait", "rearm_delay", "converter_auto_rearm"} <= opt_keys)
        self.assertIsNotNone(cf.climate_schema({"feedback_mode": "candidate"})({"feedback_mode": "candidate"}))

        # 3. Guided 2-step flow -> climate_review test_on -> off -> save clears feedback
        prof_1688 = ir_profile.compile_legacy_profile(str(ROOT), 1688)
        m28 = next(r["timings_us"] for r in prof_1688["candidate_references"] if r["number"] == "cool/auto/28")
        m29 = next(r["timings_us"] for r in prof_1688["candidate_references"] if r["number"] == "cool/auto/29")
        signed = lambda seq: [v if i % 2 == 0 else -v for i, v in enumerate(seq)]

        async def scenario():
            hass = _FakeHass(ROOT)
            flow = cf.SmartIRConfigFlow()
            flow.hass = hass
            await flow.async_step_climate({"manufacturer": "Mitsubishi Electric"})
            with patch.object(cf, "capture_profile", return_value={"modulation": 38000, "timings": signed(m28), "timestamp": int(time.time() * 1000)}):
                step2 = await flow.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xflow"})
            self.assertEqual(step2["step_id"], "climate_capture_second")
            self.assertEqual(flow._manufacturer, "Mitsubishi Heavy")
            with patch.object(cf, "capture_profile", return_value={"modulation": 38000, "timings": signed(m29), "timestamp": int(time.time() * 1000)}):
                code_step = await flow.async_step_climate_capture_second({"action": "capture_temp_up"})
            self.assertEqual(code_step["step_id"], "climate_code")
            await flow.async_step_climate_code({"device_code": 1688})
            tested = await flow.async_step_climate_review(
                {"name": "MHI", "controller_data": "zigbee2mqtt/0xflow", "feedback_mode": "protocol", "action": "test_on"}
            )
            self.assertEqual(tested["step_id"], "climate_review")
            saved = await flow.async_step_climate_review(
                {"name": "MHI", "controller_data": "zigbee2mqtt/0xflow", "feedback_mode": "off", "action": "save"}
            )
            self.assertEqual(saved["type"], "create_entry")
            self.assertEqual(saved["data"]["feedback_mode"], "off")
            self.assertFalse(saved["data"]["feedback"])

            # 4. Panasonic 1026 0.5C display, directional TX snap, 1022 exact 0.5C, 1688 1.0C
            prof_1026 = ir_profile.compile_legacy_profile(str(ROOT), 1026)
            prof_1022 = ir_profile.compile_legacy_profile(str(ROOT), 1022)
            p_245 = next(r["timings_us"] for r in prof_1022["candidate_references"] if r["number"] == "cool/low/24.5")
            dec_1026 = ir_decoder.decode_profile_protocol(p_245, prof_1026)
            self.assertEqual(dec_1026["state"]["temperature"], 24.5)

            ent_1026 = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "Pana1026",
                    "device_code": 1026,
                    "controller_data": "zigbee2mqtt/0xp1026",
                    "delay": 0,
                    "mqtt": False,
                    "unique_id": "p1026",
                    "rx_profile": prof_1026,
                    "feedback_mode": "protocol",
                    "tx_guard": 0.0,
                    "stop_wait": 0.0,
                    "rearm_delay": 0.0,
                },
                prof_1026["data"],
            )
            await ent_1026.async_added_to_hass()
            self.assertEqual(ent_1026.target_temperature_step, 0.5)
            ts = int(time.time() * 1000) + 100
            for cb in tuple(mqtt_mod.subs.get("zigbee2mqtt/0xp1026", ())):
                cb(NS(topic="zigbee2mqtt/0xp1026", retain=False, payload=json.dumps({
                    "learned_ir_timings": {"modulation": 38000, "timestamp": ts, "timings": signed(p_245)}
                })))
            self.assertEqual(ent_1026.target_temperature, 24.5)
            await ent_1026.async_set_fan_mode("high")
            self.assertEqual(ent_1026.target_temperature, 24.0)
            await ent_1026.async_set_temperature(temperature=25.0, hvac_mode="cool")
            await ent_1026.async_set_temperature(temperature=25.5)
            self.assertEqual(ent_1026.target_temperature, 26.0)
            await ent_1026.async_set_temperature(temperature=25.5)
            self.assertEqual(ent_1026.target_temperature, 25.0)
            await ent_1026.async_will_remove_from_hass()

            ent_1022 = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "Pana1022",
                    "device_code": 1022,
                    "controller_data": "zigbee2mqtt/0xp1022",
                    "delay": 0,
                    "mqtt": False,
                    "unique_id": "p1022",
                    "rx_profile": prof_1022,
                    "feedback_mode": "protocol",
                    "tx_guard": 0.0,
                    "stop_wait": 0.0,
                    "rearm_delay": 0.0,
                },
                prof_1022["data"],
            )
            await ent_1022.async_added_to_hass()
            self.assertEqual(ent_1022.target_temperature_step, 0.5)
            await ent_1022.async_set_temperature(temperature=24.5, hvac_mode="cool")
            self.assertEqual(ent_1022.target_temperature, 24.5)
            await ent_1022.async_will_remove_from_hass()

            ent_1688 = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "MHI1688",
                    "device_code": 1688,
                    "controller_data": "zigbee2mqtt/0xm1688",
                    "delay": 0,
                    "mqtt": False,
                    "unique_id": "m1688",
                    "rx_profile": prof_1688,
                    "feedback_mode": "protocol",
                    "tx_guard": 0.0,
                    "stop_wait": 0.0,
                    "rearm_delay": 0.0,
                },
                prof_1688["data"],
            )
            await ent_1688.async_added_to_hass()
            self.assertEqual(ent_1688.target_temperature_step, 1.0)
            with self.assertRaises(HAError):
                await ent_1688.async_set_temperature(temperature=24.5, hvac_mode="cool")
            await ent_1688.async_will_remove_from_hass()

        asyncio.run(scenario())

    def test_samsung_protocol_decoder_and_feedback(self):
        import base64

        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        smartir = importlib.import_module("custom_components.smartir")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        ir_decoder = importlib.import_module("custom_components.smartir.ir_decoder")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        loader = importlib.import_module("custom_components.smartir.codes_loader")

        for code in (1400, 1401, 1403, 1404, 1407, 1408, 1409, 1411):
            prof = ir_profile.compile_legacy_profile(str(ROOT), code)
            self.assertEqual(prof["protocols"], frozenset({"Samsung-AC"}), code)

        # Non-Samsung codebooks must not match Samsung-AC
        for item in loader.list_climate_catalog():
            if item["manufacturer"].strip().lower() == "samsung":
                continue
            try:
                comp = ir_profile.compile_broadlink_codebook(item["device_code"])
            except ValueError:
                continue
            for ref in comp["candidate_references"][:8]:
                dec = ir_decoder.decode_ac_ir(ref["timings_us"])
                if dec and dec.get("checksum_ok"):
                    self.assertNotEqual(dec["protocol"], "Samsung-AC", item["device_code"])

        def make_sec(b0, b1lo, b2hi, b3, b4, b5, b6):
            cnt = (
                bin(b0).count("1")
                + bin(b1lo).count("1")
                + bin(b2hi).count("1")
                + sum(bin(x).count("1") for x in (b3, b4, b5, b6))
            )
            cks = (~cnt) & 0xFF
            return [b0, ((cks & 0x0F) << 4) | b1lo, (b2hi << 4) | (cks >> 4), b3, b4, b5, b6]

        def build_timings(sections, *, with_wakeup=True):
            out = [520, 18000] if with_wakeup else []
            for idx, sec in enumerate(sections):
                if idx > 0:
                    out.append(3000)
                out.extend([3000, 9000])
                for byte in sec:
                    for bit in range(8):
                        out.extend([500, 1500 if (byte >> bit) & 1 else 500])
                out.append(500)
            return out

        s_hdr_on = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xF0)
        s_hdr_quiet = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x20, 0xF0)
        s_hdr_off = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xC0)
        s_mid = make_sec(0x01, 0x2, 0x0, 0x00, 0x00, 0x00, 0x00)

        # 2-section ON cool/25/low, 3-section Power-ON heat/22/turbo, quiet, and 3-section OFF
        dec_cool = ir_decoder.decode_ac_ir(build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xF, 0x71, 0x90, 0x15, 0xF0)]))
        self.assertEqual(
            (dec_cool["protocol"], dec_cool["checksum_ok"], dec_cool["power"], dec_cool["mode"], dec_cool["temperature"], dec_cool["fan"]),
            ("Samsung-AC", True, "ON", "cool", 25.0, "low"),
        )
        dec_3sec_on = ir_decoder.decode_ac_ir(build_timings([s_hdr_on, s_mid, make_sec(0x01, 0x2, 0xF, 0x71, 0x60, 0x4F, 0xF0)]))
        self.assertEqual(
            (dec_3sec_on["protocol"], dec_3sec_on["checksum_ok"], dec_3sec_on["power"], dec_3sec_on["mode"], dec_3sec_on["temperature"], dec_3sec_on["fan"]),
            ("Samsung-AC", True, "ON", "heat", 22.0, "turbo"),
        )
        dec_quiet = ir_decoder.decode_ac_ir(build_timings([s_hdr_quiet, make_sec(0x01, 0x2, 0xF, 0x71, 0x80, 0x11, 0xF0)], with_wakeup=False))
        self.assertEqual((dec_quiet["checksum_ok"], dec_quiet["fan"]), (True, "quiet"))
        dec_off = ir_decoder.decode_ac_ir(build_timings([s_hdr_off, s_mid, make_sec(0x01, 0x2, 0xF, 0x71, 0x80, 0x1F, 0xC0)]))
        self.assertEqual((dec_off["checksum_ok"], dec_off["power"], dec_off["mode"]), (True, "OFF", "off"))

        # Corrupt checksum must be rejected
        bad_sec = make_sec(0x01, 0x2, 0xF, 0x71, 0x90, 0x15, 0xF0)
        bad_sec[1] ^= 0x10
        bad_dec = ir_decoder.decode_ac_ir(build_timings([s_hdr_on, bad_sec]))
        self.assertIsNotNone(bad_dec)
        self.assertFalse(bad_dec["checksum_ok"])

        # End-to-end SmartIRClimate feedback sync on Samsung code 1400 in protocol mode
        signed = lambda seq: [v if i % 2 == 0 else -v for i, v in enumerate(seq)]

        async def run_climate_sync():
            hass = _FakeHass(ROOT)
            prof_1400 = ir_profile.compile_legacy_profile(str(ROOT), 1400)
            ent = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "SamsungAC",
                    "device_code": 1400,
                    "controller_data": "zigbee2mqtt/0xsam",
                    "delay": 0,
                    "mqtt": False,
                    "unique_id": "sam1400",
                    "rx_profile": prof_1400,
                    "feedback_mode": "protocol",
                    "tx_guard": 0.0,
                    "stop_wait": 0.0,
                    "rearm_delay": 0.0,
                },
                prof_1400["data"],
            )
            await ent.async_added_to_hass()
            ts = int(time.time() * 1000) + 100
            for idx, frame in enumerate((
                build_timings([s_hdr_on, s_mid, make_sec(0x01, 0x2, 0xF, 0x71, 0x80, 0x15, 0xF0)]),
                build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xB, 0x71, 0xA0, 0x19, 0xF0)]),
                build_timings([s_hdr_off, s_mid, make_sec(0x01, 0x2, 0xF, 0x71, 0x80, 0x1F, 0xC0)]),
            )):
                for cb in tuple(mqtt_mod.subs.get("zigbee2mqtt/0xsam", ())):
                    cb(NS(topic="zigbee2mqtt/0xsam", retain=False, payload=json.dumps({
                        "learned_ir_timings": {"modulation": 38000, "timestamp": ts + idx * 100, "timings": signed(frame)}
                    })))
                if idx == 0:
                    self.assertEqual((ent.hvac_mode, ent.target_temperature, ent.fan_mode), ("cool", 24.0, "low"))
                elif idx == 1:
                    self.assertEqual((ent.hvac_mode, ent.target_temperature, ent.fan_mode), ("cool", 26.0, "med"))
                else:
                    self.assertEqual(ent.hvac_mode, "off")
            await ent.async_will_remove_from_hass()

        asyncio.run(run_climate_sync())

    def test_lg28_lg2_dual_inverter_decoder_and_feedback(self):
        import base64

        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        smartir = importlib.import_module("custom_components.smartir")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        ir_decoder = importlib.import_module("custom_components.smartir.ir_decoder")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        loader = importlib.import_module("custom_components.smartir.codes_loader")

        # 1. All compilable bundled LG1 & LG2 (+ Friedrich LG2 3200) codebooks must infer LG-28
        for code in (1061, 1062, 1063, 1064, 1065, 1066, 1068, 1069, 1070, 3200):
            prof = ir_profile.compile_legacy_profile(str(ROOT), code)
            self.assertEqual(prof["protocols"], frozenset({"LG-28"}), code)

        # Non-LG / non-Friedrich codebooks must not false-match LG-28
        for item in loader.list_climate_catalog():
            if item["manufacturer"].strip().lower() in ("lg", "friedrich"):
                continue
            try:
                comp = ir_profile.compile_broadlink_codebook(item["device_code"])
            except ValueError:
                continue
            for ref in comp["candidate_references"][:8]:
                dec = ir_decoder.decode_ac_ir(ref["timings_us"])
                if dec and dec.get("checksum_ok"):
                    self.assertNotEqual(dec["protocol"], "LG-28", item["device_code"])

        def build_lg_timings(val: int, *, hdr=(3334, 9934), mark=535, space0=520, space1=1590):
            out = [hdr[0], hdr[1]]
            for bit in range(27, -1, -1):
                out.extend([mark, space1 if (val >> bit) & 1 else space0])
            out.append(mark)
            return out

        # 2. Direct decode of LG2 / Dual Inverter frames (including 4-bit fan nibbles 0x9, 0xA & non-state filter)
        cases = (
            (0x88C0051, ("OFF", "off", None, None)),
            (0x880815E, ("ON", "cool", 16.0, "auto")),
            (0x8808109, ("ON", "cool", 16.0, "low")),
            (0x8808192, ("ON", "cool", 16.0, "med-low (2)")),
            (0x88081A3, ("ON", "cool", 16.0, "med-high (4)")),
            (0x880814D, ("ON", "cool", 16.0, "high")),
            (0x880999B, ("ON", "dry", 24.0, "med-low (2)")),
            (0x880A32F, ("ON", "fan_only", None, "mid")),
            (0x880A352, ("ON", "fan_only", None, "auto")),
        )
        for code_val, exp in cases:
            dec = ir_decoder.decode_ac_ir(build_lg_timings(code_val))
            self.assertIsNotNone(dec, f"0x{code_val:07X}")
            self.assertEqual(dec["protocol"], "LG-28")
            self.assertTrue(dec["checksum_ok"], f"0x{code_val:07X}")
            self.assertEqual(dec["extra"]["variant"], "LG2")
            self.assertEqual((dec["power"], dec["mode"], dec["temperature"], dec["fan"]), exp, f"0x{code_val:07X}")

        # 6-speed codebook 1066 fan mapping for Dual Inverter nibbles 0x9 -> level2 and 0xA -> level4
        prof_1066 = ir_profile.compile_legacy_profile(str(ROOT), 1066)
        mapped_l2 = ir_decoder.decode_profile_protocol(build_lg_timings(0x8808192), prof_1066)
        mapped_l4 = ir_decoder.decode_profile_protocol(build_lg_timings(0x88081A3), prof_1066)
        self.assertEqual(mapped_l2["state"]["fan"], "level2")
        self.assertEqual(mapped_l4["state"]["fan"], "level4")

        # Non-state special LG frames (Display Light 0x88C00A6, Swing 0x8813149) must return None
        self.assertIsNone(ir_decoder.decode_ac_ir(build_lg_timings(0x88C00A6)))
        self.assertIsNone(ir_decoder.decode_ac_ir(build_lg_timings(0x8813149)))

        # 3. End-to-end SmartIRClimate feedback with 4-speed LG2 custom codebook
        # (cool/mid uses 0x9, fan_only/mid uses 0x2)
        to_b64 = lambda timings: base64.b64encode(bytes(smartir.Helper.lirc2broadlink(timings))).decode("ascii")
        lg_val = lambda m_nib, temp_c, f_nib: (
            (0x880 << 16)
            | ((m_nib & 0xF) << 12)
            | (((temp_c - 15) & 0xF) << 8)
            | ((f_nib & 0xF) << 4)
            | ((0 + m_nib + (temp_c - 15) + f_nib) & 0xF)
        )
        lg_profile_90003 = {
            "manufacturer": "LG",
            "supportedModels": ["Dual Inverter Test"],
            "supportedController": "Broadlink",
            "commandsEncoding": "Base64",
            "minTemperature": 16,
            "maxTemperature": 30,
            "precision": 1,
            "operationModes": ["cool", "dry", "fan_only"],
            "fanModes": ["auto", "low", "mid", "high"],
            "commands": {
                "off": to_b64(build_lg_timings(0x88C0051)),
                "cool": {
                    fan: {str(t): to_b64(build_lg_timings(lg_val(8, t, fn))) for t in range(16, 31)}
                    for fan, fn in (("auto", 5), ("low", 0), ("mid", 9), ("high", 4))
                },
                "dry": {
                    "auto": {str(t): to_b64(build_lg_timings(0x880999B)) for t in range(16, 31)}
                },
                "fan_only": {
                    fan: to_b64(build_lg_timings(lg_val(0xA, 18, fn)))
                    for fan, fn in (("auto", 5), ("low", 0), ("mid", 2), ("high", 4))
                },
            },
        }
        signed = lambda seq: [v if i % 2 == 0 else -v for i, v in enumerate(seq)]

        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "codes"
            (custom_dir / "climate").mkdir(parents=True)
            (custom_dir / "climate" / "90003.json").write_text(json.dumps(lg_profile_90003), encoding="utf-8")

            with patch.object(loader, "CUSTOM_CODES_DIR", custom_dir):
                prof_90003 = ir_profile.compile_legacy_profile(tmp, 90003)
                self.assertEqual(prof_90003["protocols"], frozenset({"LG-28"}))
                self.assertIsNone(prof_90003["auto_decoder"])

                async def run_lg_climate():
                    hass = _FakeHass(ROOT)
                    topic = "zigbee2mqtt/0xlg90003"
                    ent = climate_mod.SmartIRClimate(
                        hass,
                        {
                            "name": "LG90003",
                            "device_code": 90003,
                            "controller_data": topic,
                            "delay": 0,
                            "mqtt": False,
                            "unique_id": "lg90003",
                            "rx_profile": prof_90003,
                            "feedback_mode": "protocol",
                            "tx_guard": 0.0,
                            "stop_wait": 0.0,
                            "rearm_delay": 0.0,
                        },
                        prof_90003["data"],
                    )
                    await ent.async_added_to_hass()
                    self.assertEqual(ent.extra_state_attributes["smartir_feedback_protocols"], ["LG-28"])

                    ts = int(time.time() * 1000) + 100
                    steps = (
                        (0x880899A, ("cool", 24.0, "mid")),
                        (0x8808A02, ("cool", 25.0, "low")),
                        (0x8808743, ("cool", 22.0, "high")),
                        (0x880A32F, ("fan_only", None, "mid")),
                        (0x880999B, ("dry", 24.0, "auto")),
                        (0x88C0051, ("off", 24.0, "auto")),
                    )
                    for idx, (raw_val, exp_state) in enumerate(steps):
                        frame = build_lg_timings(raw_val)
                        for cb in tuple(mqtt_mod.subs.get(topic, ())):
                            cb(NS(topic=topic, retain=False, payload=json.dumps({
                                "learned_ir_timings": {"modulation": 38000, "timestamp": ts + idx * 100, "timings": signed(frame)}
                            })))
                        self.assertEqual(
                            (ent.hvac_mode, ent.target_temperature, ent.fan_mode),
                            exp_state,
                            f"0x{raw_val:07X}",
                        )
                    await ent.async_will_remove_from_hass()

                asyncio.run(run_lg_climate())

    def test_samsung_3sec_matching_and_custom_priority(self):
        import base64

        _install_stubs()
        smartir = importlib.import_module("custom_components.smartir")
        cf = importlib.import_module("custom_components.smartir.config_flow")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        loader = importlib.import_module("custom_components.smartir.codes_loader")

        def make_sec(b0, b1lo, b2hi, b3, b4, b5, b6):
            cnt = (
                bin(b0).count("1")
                + bin(b1lo).count("1")
                + bin(b2hi).count("1")
                + sum(bin(x).count("1") for x in (b3, b4, b5, b6))
            )
            cks = (~cnt) & 0xFF
            return [b0, ((cks & 0x0F) << 4) | b1lo, (b2hi << 4) | (cks >> 4), b3, b4, b5, b6]

        def build_timings(sections, *, mark=500, space0=500, space1=1520):
            out = [520, 18050]
            for idx, sec in enumerate(sections):
                if idx > 0:
                    out.append(3000)
                out.extend([3000, 9020])
                for byte in sec:
                    for bit in range(8):
                        out.extend([mark, space1 if (byte >> bit) & 1 else space0])
                out.append(mark)
            return out

        def to_b64(timings):
            return base64.b64encode(bytes(smartir.Helper.lirc2broadlink(timings))).decode("ascii")

        s_hdr_on = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xF0)
        s_hdr_off = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xC0)
        s_mid = make_sec(0x01, 0x2, 0x0, 0x00, 0x00, 0x00, 0x00)
        custom_profile = {
            "manufacturer": "Samsung",
            "supportedModels": ["CustomSam-90002"],
            "supportedController": "Broadlink",
            "commandsEncoding": "Base64",
            "minTemperature": 18,
            "maxTemperature": 30,
            "precision": 1,
            "operationModes": ["cool"],
            "fanModes": ["auto", "low"],
            "commands": {
                "off": to_b64(build_timings([s_hdr_off, s_mid, make_sec(0x01, 0x2, 0xA, 0x71, 0x30, 0x21, 0xC0)])),
                "cool": {
                    "auto": {
                        str(t): to_b64(build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xB, 0x71, (t - 16) << 4, 0x11, 0xF0)]))
                        for t in range(18, 31)
                    },
                    "low": {
                        str(t): to_b64(build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xF, 0x71, (t - 16) << 4, 0x15, 0xF0)]))
                        for t in range(18, 31)
                    },
                },
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "codes"
            (custom_dir / "climate").mkdir(parents=True)
            (custom_dir / "climate" / "90002.json").write_text(json.dumps(custom_profile), encoding="utf-8")

            with patch.object(loader, "CUSTOM_CODES_DIR", custom_dir):
                catalog = ir_profile.bundled_catalog()
                schema = cf.code_schema(catalog, "Samsung", [{"device_code": 90002, "similarity": 0.99, "delta_match": 1.0}])
                labels = list(schema.schema.values())[0]
                choices_validator = next(iter(schema.schema.values()))
                # Verify [Custom] badge in code_schema
                custom_entries = [c for c in catalog if c["device_code"] == 90002]
                self.assertTrue(custom_entries and custom_entries[0]["custom"])

                # (a) 3-section Power-ON Cool 24 FE + 2-section Cool 25 FE -> 90002 ranks #1 with delta_match=1.0
                on_3sec = build_timings([s_hdr_on, s_mid, make_sec(0x01, 0x2, 0xF, 0x71, 0x80, 0x11, 0xF0)])
                temp_2sec = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xF, 0x71, 0x90, 0x11, 0xF0)])
                res_3sec = ir_profile.match_bundled_manufacturer("Samsung", on_3sec, limit=5, extra_timings_us=[temp_2sec])
                self.assertEqual(res_3sec["candidates"][0]["device_code"], 90002)
                self.assertEqual(res_3sec["candidates"][0]["delta_match"], 1.0)
                self.assertTrue(res_3sec["candidates"][0]["custom"])

                # (b) 2-section Cool 24->25 FE (auto swing mismatch -> protocol, low -> exact candidate, 90002 still #1)
                c24_2sec = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xF, 0x71, 0x80, 0x11, 0xF0)])
                res_2sec = ir_profile.match_bundled_manufacturer("Samsung", c24_2sec, limit=5, extra_timings_us=[temp_2sec])
                self.assertEqual(res_2sec["candidates"][0]["device_code"], 90002)
                self.assertEqual(res_2sec["status"], "protocol")

                low24_2sec = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xF, 0x71, 0x80, 0x15, 0xF0)])
                low25_2sec = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xF, 0x71, 0x90, 0x15, 0xF0)])
                res_low = ir_profile.match_bundled_manufacturer("Samsung", low24_2sec, limit=5, extra_timings_us=[low25_2sec])
                self.assertEqual(res_low["candidates"][0]["device_code"], 90002)
                self.assertEqual(res_low["status"], "candidate")

                # (c) Midea-48 Samsung remote (code 1405) must still rank 1405 #1, never hijacked by custom 90002
                comp_1405 = ir_profile.compile_broadlink_codebook(1405)
                m24 = next(r["timings_us"] for r in comp_1405["candidate_references"] if r["number"] == "cool/low/24")
                m25 = next(r["timings_us"] for r in comp_1405["candidate_references"] if r["number"] == "cool/low/25")
                res_1405 = ir_profile.match_bundled_manufacturer("Samsung", m24, limit=5, extra_timings_us=[m25])
                self.assertEqual(res_1405["candidates"][0]["device_code"], 1405)

                # (d) Wrong-brand fallback detects Samsung and still ranks 90002 #1
                signed = lambda seq: [v if i % 2 == 0 else -v for i, v in enumerate(seq)]

                async def run_fallback():
                    hass = _FakeHass(ROOT)
                    flow = cf.SmartIRConfigFlow()
                    flow.hass = hass
                    await flow.async_step_climate({"manufacturer": "Daikin"})
                    with patch.object(cf, "capture_profile", return_value={"modulation": 38000, "timings": signed(on_3sec), "timestamp": int(time.time() * 1000)}):
                        step2 = await flow.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xsamflow"})
                    self.assertEqual(step2["step_id"], "climate_capture_second")
                    self.assertEqual(flow._manufacturer, "Samsung")
                    with patch.object(cf, "capture_profile", return_value={"modulation": 38000, "timings": signed(temp_2sec), "timestamp": int(time.time() * 1000)}):
                        code_step = await flow.async_step_climate_capture_second({"action": "capture_temp_up"})
                    self.assertEqual(code_step["step_id"], "climate_code")
                    self.assertEqual(flow._shortlisted_codes[0], 90002)
                    choices_map = next(iter(code_step["data_schema"].schema.values()))
                    # Test directly with choices dict produced by code_schema
                    _ = choices_map
                    _ = choices_validator
                    _ = labels

                asyncio.run(run_fallback())

                # Verify exact [Custom] text via mock schema or direct call
                with patch.object(cf.vol, "In", side_effect=lambda choices: choices):
                    raw_schema = cf.code_schema(catalog, "Samsung", [res_3sec["candidates"][0]])
                    rendered = next(iter(raw_schema.schema.values()))
                    self.assertIn("[Custom]", rendered[90002])

    def test_zs06_pause_renewal_disarm_and_options_unpause(self):
        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        HAError = sys.modules["homeassistant.exceptions"].HomeAssistantError
        cf = importlib.import_module("custom_components.smartir.config_flow")
        zs06_mod = importlib.import_module("custom_components.smartir.zs06")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        async def scenario():
            hass = _FakeHass(ROOT)
            profile = ir_profile.compile_legacy_profile(str(ROOT), 1000)

            # 1. reset_learning_on_start=True with feedback=False disarms stale learn_ir_code on startup
            mqtt_mod.published.clear()
            ctrl_off = zs06_mod.ZS06Controller(hass, "Zigbee2MQTT-ZS06", "RawTimings", "zigbee2mqtt/0xoff", 0)
            await ctrl_off.async_start(profile, lambda *_: None, feedback=False, reset_learning_on_start=True)
            await asyncio.sleep(0.02)
            self.assertIn(("zigbee2mqtt/0xoff/set", {"learn_ir_code": "OFF"}), mqtt_mod.published)
            await ctrl_off.async_close()

            # 2. Lease renewal (paused=True -> paused=True) extends deadline without sending duplicate learn_ir_code: OFF
            mqtt_mod.published.clear()
            ctrl = zs06_mod.ZS06Controller(hass, "Zigbee2MQTT-ZS06", "RawTimings", "zigbee2mqtt/0xlease", 0)
            await ctrl.async_start(profile, lambda *_: None, feedback=True, converter_auto_rearm=True)
            await asyncio.sleep(0.02)
            mqtt_mod.published.clear()

            await ctrl.async_set_feedback_pause(True, timeout=20)
            first_deadline = ctrl._pause_deadline
            self.assertEqual(len(mqtt_mod.published), 2)
            mqtt_mod.published.clear()

            await ctrl.async_set_feedback_pause(True, timeout=60)
            self.assertGreater(ctrl._pause_deadline, first_deadline)
            self.assertEqual(mqtt_mod.published, [])

            # Actionable error message includes auto-resume seconds and recovery hint
            with self.assertRaises(HAError) as ctx:
                await ctrl.send({"tx": profile["data"]["commands"]["off"]})
            self.assertIn("auto-resumes in", str(ctx.exception))
            self.assertIn("SmartIR Configure", str(ctx.exception))

            # 3. OptionsFlow exposes resume_feedback when paused, unpauses immediately, and does not persist it
            hass.data.setdefault("smartir_zs06", {})["zigbee2mqtt/0xlease"] = ctrl
            climate_entry = NS(
                entry_id="entry_lease",
                unique_id="zigbee2mqtt/0xlease",
                data={
                    "kind": "climate",
                    "name": "AC",
                    "device_code": 1000,
                    "controller_data": "zigbee2mqtt/0xlease",
                    "feedback_mode": "protocol",
                },
                options={},
            )
            hass._entries.append(climate_entry)
            flow = cf.SmartIRConfigFlow.async_get_options_flow(climate_entry)
            flow.hass = hass
            flow.handler = climate_entry.entry_id
            form = await flow.async_step_init()
            opt_keys = {getattr(k, "schema", k) for k in form["data_schema"].schema}
            self.assertIn("resume_feedback", opt_keys)
            self.assertIn("paused", form["description_placeholders"]["pause_status"])

            res = await flow.async_step_init({
                "name": "AC",
                "device_code": 1000,
                "controller_data": "zigbee2mqtt/0xlease",
                "feedback_mode": "protocol",
                "resume_feedback": True,
            })
            self.assertEqual(res["type"], "create_entry")
            self.assertNotIn("resume_feedback", res["data"])
            self.assertFalse(ctrl.feedback_paused)

            # 4. Resuming while feedback=False also sends learn_ir_code: OFF
            ctrl.feedback = False
            await ctrl.async_set_feedback_pause(True, timeout=30)
            mqtt_mod.published.clear()
            await ctrl.async_set_feedback_pause(False)
            self.assertIn(("zigbee2mqtt/0xlease/set", {"learn_ir_code": "OFF"}), mqtt_mod.published)
            await ctrl.async_close()

        asyncio.run(scenario())

    def test_universal_auto_decoder_zero_code_feedback(self):
        import base64
        import random

        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        smartir = importlib.import_module("custom_components.smartir")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        ir_auto = importlib.import_module("custom_components.smartir.ir_auto_decoder")
        ir_decoder = importlib.import_module("custom_components.smartir.ir_decoder")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        loader = importlib.import_module("custom_components.smartir.codes_loader")

        signed = lambda seq: [v if i % 2 == 0 else -v for i, v in enumerate(seq)]
        jitter_frame = lambda seq, seed: [min(65535, max(80, t + random.Random(seed).randint(-60, 60))) for t in seq]

        async def check_builtin_undecoded():
            hass = _FakeHass(ROOT)
            for idx, code in enumerate((1280, 1080, 3241, 1340)):
                prof = ir_profile.compile_legacy_profile(str(ROOT), code)
                self.assertEqual(prof["protocols"], frozenset(), code)
                self.assertIsNotNone(prof["auto_decoder"], code)

                topic = f"zigbee2mqtt/0xauto_{code}"
                ent = climate_mod.SmartIRClimate(
                    hass,
                    {
                        "name": f"Auto{code}",
                        "device_code": code,
                        "controller_data": topic,
                        "delay": 0,
                        "mqtt": False,
                        "unique_id": f"auto_{code}",
                        "rx_profile": prof,
                        "feedback_mode": "protocol",
                        "tx_guard": 0.0,
                        "stop_wait": 0.0,
                        "rearm_delay": 0.0,
                    },
                    prof["data"],
                )
                await ent.async_added_to_hass()
                self.assertEqual(ent.extra_state_attributes["smartir_feedback_protocols"], ["Auto-Inferred"])
                self.assertIn("smartir_auto_decoder", ent.extra_state_attributes)

                refs = prof["candidate_references"]
                cool_refs = [r for r in refs if r["state"].get("power") == "on" and r["state"].get("mode") == "cool" and r["state"].get("temperature") is not None]
                on1 = cool_refs[0]
                on2 = cool_refs[-1]
                alt_ref = next((r for r in refs if r["state"].get("power") == "on" and r["state"].get("mode") != "cool"), None)
                off_ref = next((r for r in refs if r["state"].get("power") == "off"), None)

                ts = int(time.time() * 1000) + 100
                steps = [on1, on2]
                if alt_ref is not None:
                    steps.append(alt_ref)
                if off_ref is not None:
                    steps.append(off_ref)

                for step_i, ref in enumerate(steps):
                    noisy = jitter_frame(ref["timings_us"], code * 100 + step_i)
                    for cb in tuple(mqtt_mod.subs.get(topic, ())):
                        cb(NS(topic=topic, retain=False, payload=json.dumps({
                            "learned_ir_timings": {"modulation": 38000, "timestamp": ts + step_i * 10, "timings": signed(noisy)}
                        })))
                    st = ref["state"]
                    if st["power"] == "off":
                        self.assertEqual(ent.hvac_mode, "off", code)
                    else:
                        self.assertEqual(ent.hvac_mode, st["mode"], (code, ref["number"]))
                        if st["temperature"] is not None:
                            self.assertEqual(ent.target_temperature, st["temperature"], (code, ref["number"]))
                        if st["fan"] is not None and ent.fan_mode is not None:
                            self.assertEqual(ent.fan_mode, st["fan"], (code, ref["number"]))
                await ent.async_will_remove_from_hass()

        asyncio.run(check_builtin_undecoded())

        # 2. Brand-new fictional "BrandX" codebook with custom checksum + unlearned swing bit + 2/3-section frames
        def build_brandx_frame(sections, *, mark=480, space0=480, space1=1450):
            out = [480, 16000]
            for s_idx, sec in enumerate(sections):
                if s_idx > 0:
                    out.append(2800)
                out.extend([3200, 8800])
                for byte in sec:
                    for bit in range(8):
                        out.extend([mark, space1 if (byte >> bit) & 1 else space0])
                out.append(mark)
            return out

        def bx_section(power_on, mode_code, temp, fan_code, swing_bit):
            # Byte0=0xA5, Byte1=0x5A, Byte2=(temp-16)<<4 | swing_bit, Byte3=(mode_code<<4)|fan_code|(0x80 if power_on else 0), Byte4=XOR+0x3C checksum
            b0, b1 = 0xA5, 0x5A
            b2 = (((temp - 16) & 0x0F) << 4) | (swing_bit & 0x0F)
            b3 = (0x80 if power_on else 0x00) | ((mode_code & 0x07) << 4) | (fan_code & 0x0F)
            b4 = (b0 ^ b1 ^ b2 ^ b3 ^ 0x3C) & 0xFF
            return [b0, b1, b2, b3, b4]

        to_b64 = lambda timings: base64.b64encode(bytes(smartir.Helper.lirc2broadlink(timings))).decode("ascii")
        bx_hdr = [0xD1, 0x2E, 0x01, 0x00, 0xFE]
        bx_mid = [0xD2, 0x2D, 0x00, 0x00, 0xFF]
        mode_codes = {"cool": 1, "heat": 2, "dry": 3}
        fan_codes = {"auto": 0, "low": 1, "high": 3}

        brandx_profile = {
            "manufacturer": "BrandX",
            "supportedModels": ["BX-2026"],
            "supportedController": "Broadlink",
            "commandsEncoding": "Base64",
            "minTemperature": 18,
            "maxTemperature": 30,
            "precision": 1,
            "operationModes": ["cool", "heat", "dry"],
            "fanModes": ["auto", "low", "high"],
            "commands": {
                "off": to_b64(build_brandx_frame([bx_hdr, bx_mid, bx_section(False, 1, 24, 0, 0)])),
                **{
                    mode: {
                        fan: {
                            str(t): to_b64(build_brandx_frame([bx_hdr, bx_section(True, m_code, t, f_code, 0)]))
                            for t in range(18, 31)
                        }
                        for fan, f_code in fan_codes.items()
                    }
                    for mode, m_code in mode_codes.items()
                },
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "codes"
            (custom_dir / "climate").mkdir(parents=True)
            (custom_dir / "climate" / "95001.json").write_text(json.dumps(brandx_profile), encoding="utf-8")

            with patch.object(loader, "CUSTOM_CODES_DIR", custom_dir):
                prof_bx = ir_profile.compile_legacy_profile(tmp, 95001)
                self.assertEqual(prof_bx["protocols"], frozenset())
                auto_dec = prof_bx["auto_decoder"]
                self.assertIsNotNone(auto_dec)
                self.assertTrue(auto_dec["summary"]["factored"])
                self.assertEqual(auto_dec["summary"]["fields"]["temperature"], "factored")
                self.assertEqual(auto_dec["summary"]["fields"]["mode"], "factored")
                self.assertEqual(auto_dec["summary"]["fields"]["fan"], "factored")

                # Flip unlearned swing_bit=1 (+ recompute checksum) & add +-60us jitter:
                cool25_flipped = jitter_frame(build_brandx_frame([bx_hdr, bx_section(True, 1, 25, 1, 1)]), 77)
                cool26_flipped = jitter_frame(build_brandx_frame([bx_hdr, bx_section(True, 1, 26, 1, 1)]), 78)
                power_on_3sec = jitter_frame(build_brandx_frame([bx_hdr, bx_mid, bx_section(True, 2, 22, 3, 1)]), 79)
                power_off_3sec = jitter_frame(build_brandx_frame([bx_hdr, bx_mid, bx_section(False, 1, 24, 0, 0)]), 80)

                # Matching ranks 95001 #1 even with flipped swing bits
                m_res = ir_profile.match_bundled_manufacturer("BrandX", cool25_flipped, limit=5, extra_timings_us=[cool26_flipped])
                self.assertEqual(m_res["candidates"][0]["device_code"], 95001)
                self.assertTrue(m_res["candidates"][0]["proto_match"])

                async def run_brandx():
                    hass = _FakeHass(ROOT)
                    topic = "zigbee2mqtt/0xbrandx"
                    ent = climate_mod.SmartIRClimate(
                        hass,
                        {
                            "name": "BrandXAC",
                            "device_code": 95001,
                            "controller_data": topic,
                            "delay": 0,
                            "mqtt": False,
                            "unique_id": "bx95001",
                            "rx_profile": prof_bx,
                            "feedback_mode": "protocol",
                            "tx_guard": 0.0,
                            "stop_wait": 0.0,
                            "rearm_delay": 0.0,
                        },
                        prof_bx["data"],
                    )
                    await ent.async_added_to_hass()
                    ts = int(time.time() * 1000) + 100
                    for idx, (frame, exp) in enumerate((
                        (power_on_3sec, ("heat", 22.0, "high")),
                        (cool25_flipped, ("cool", 25.0, "low")),
                        (power_off_3sec, ("off", 25.0, "low")),
                    )):
                        for cb in tuple(mqtt_mod.subs.get(topic, ())):
                            cb(NS(topic=topic, retain=False, payload=json.dumps({
                                "learned_ir_timings": {"modulation": 38000, "timestamp": ts + idx * 100, "timings": signed(frame)}
                            })))
                        self.assertEqual((ent.hvac_mode, ent.target_temperature, ent.fan_mode), exp)
                    await ent.async_will_remove_from_hass()

                asyncio.run(run_brandx())

                # 3. Cross-brand rejection: Fujitsu 1280 and BrandX must reject other brands & short TV frames
                prof_1280 = ir_profile.compile_legacy_profile(str(ROOT), 1280)
                tv_frame = [9000, 4500] + [560, 560, 560, 1690] * 16 + [560]
                self.assertIsNone(ir_decoder.decode_profile_protocol(tv_frame, prof_1280))
                self.assertIsNone(ir_decoder.decode_profile_protocol(tv_frame, prof_bx))
                for other_code in (1026, 1100, 1180, 1400):
                    other_prof = ir_profile.compile_legacy_profile(str(ROOT), other_code)
                    sample = next(r["timings_us"] for r in other_prof["candidate_references"] if r["state"]["power"] == "on")
                    self.assertIsNone(ir_auto.decode_auto_protocol(sample, prof_1280["auto_decoder"], prof_1280), other_code)
                    self.assertIsNone(ir_auto.decode_auto_protocol(sample, auto_dec, prof_bx), other_code)

    def test_codes_loader_legacy_disk_custom_detection_and_corrupt_fallback(self):
        import base64

        _install_stubs()
        smartir = importlib.import_module("custom_components.smartir")
        loader = importlib.import_module("custom_components.smartir.codes_loader")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        def make_sec(b0, b1lo, b2hi, b3, b4, b5, b6):
            cnt = (
                bin(b0).count("1")
                + bin(b1lo).count("1")
                + bin(b2hi).count("1")
                + sum(bin(x).count("1") for x in (b3, b4, b5, b6))
            )
            cks = (~cnt) & 0xFF
            return [b0, ((cks & 0x0F) << 4) | b1lo, (b2hi << 4) | (cks >> 4), b3, b4, b5, b6]

        def build_timings(sections):
            out = [520, 18000]
            for idx, sec in enumerate(sections):
                if idx > 0:
                    out.append(3000)
                out.extend([3000, 9000])
                for byte in sec:
                    for bit in range(8):
                        out.extend([500, 1500 if (byte >> bit) & 1 else 500])
                out.append(500)
            return out

        to_b64 = lambda timings: base64.b64encode(bytes(smartir.Helper.lirc2broadlink(timings))).decode("ascii")
        s_hdr_on = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xF0)
        s_hdr_off = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xC0)
        s_mid = make_sec(0x01, 0x2, 0x0, 0x00, 0x00, 0x00, 0x00)

        # Custom 90002 learned with horizontal swing (0xB)
        custom_90002 = {
            "manufacturer": "Samsung",
            "supportedModels": ["test1"],
            "supportedController": "Broadlink",
            "commandsEncoding": "Base64",
            "minTemperature": 18,
            "maxTemperature": 30,
            "precision": 1,
            "operationModes": ["cool"],
            "fanModes": ["auto"],
            "commands": {
                "off": to_b64(build_timings([s_hdr_off, s_mid, make_sec(0x01, 0x2, 0xA, 0x71, 0x30, 0x21, 0xC0)])),
                "cool": {
                    "auto": {
                        str(t): to_b64(build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xB, 0x71, (t - 16) << 4, 0x11, 0xF0)]))
                        for t in range(18, 31)
                    }
                },
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "codes"
            cdir = custom_dir / "climate"
            cdir.mkdir(parents=True)

            # 1. Exact copies of built-in Samsung files (legacy SmartIR leftover on disk)
            for code in (1400, 1402):
                (cdir / f"{code}.json").write_text(loader.load_codebook_text("climate", code), encoding="utf-8")

            # 2. Same JSON semantics as built-in 1401, different whitespace/formatting
            raw_1401 = json.loads(loader.load_codebook_text("climate", 1401))
            (cdir / "1401.json").write_text(json.dumps(raw_1401, indent=2, sort_keys=True), encoding="utf-8")

            # 3. Older legacy snapshot of 1101 (identical commands, older subset of supportedModels)
            raw_1101 = json.loads(loader.load_codebook_text("climate", 1101))
            expected_1101_models = tuple(raw_1101["supportedModels"])
            self.assertGreater(len(expected_1101_models), 2)
            old_1101 = dict(raw_1101)
            old_1101["supportedModels"] = list(expected_1101_models[:2])
            (cdir / "1101.json").write_text(json.dumps(old_1101), encoding="utf-8")

            # 4. Genuinely edited built-in 1000 (modified model not in builtin)
            edited_1000 = json.loads(loader.load_codebook_text("climate", 1000))
            edited_1000["supportedModels"] = ["MyCustomAC-1000"]
            (cdir / "1000.json").write_text(json.dumps(edited_1000), encoding="utf-8")

            # 5. Brand-new custom code 90002 (not in codes_builtin.zip)
            (cdir / "90002.json").write_text(json.dumps(custom_90002), encoding="utf-8")

            # 6. Corrupt JSON for legacy built-in 1185 vs corrupt custom 99999
            (cdir / "1185.json").write_text("{corrupt legacy json", encoding="utf-8")
            (cdir / "99999.json").write_text("{corrupt custom json", encoding="utf-8")

            with patch.object(loader, "CUSTOM_CODES_DIR", custom_dir):
                by_code = {item["device_code"]: item for item in loader.list_climate_catalog()}
                self.assertFalse(by_code[1400]["custom"])
                self.assertFalse(by_code[1401]["custom"])
                self.assertFalse(by_code[1402]["custom"])
                self.assertFalse(by_code[1101]["custom"])
                self.assertEqual(by_code[1101]["models"], expected_1101_models)
                self.assertTrue(by_code[1000]["custom"])
                self.assertEqual(by_code[1000]["models"], ("MyCustomAC-1000",))
                self.assertTrue(by_code[90002]["custom"])
                self.assertFalse(by_code[1185]["custom"])

                # Corrupt legacy built-in falls back to valid zip; corrupt non-builtin stays raw
                loaded_1185 = json.loads(loader.load_codebook_text("climate", 1185))
                self.assertIsInstance(loaded_1185, dict)
                with self.assertRaises(json.JSONDecodeError):
                    json.loads(loader.load_codebook_text("climate", 99999))

                # Real HC .15 matching scenario: remote pressed with vertical swing (0xA)
                # Matches 1401 at 100% and 90002 at 99%, yet 90002 [Custom] must rank #1!
                comp_1401 = ir_profile.compile_broadlink_codebook(1401)
                v24 = next(
                    r["timings_us"]
                    for r in comp_1401["candidate_references"]
                    if r["state"].get("mode") == "cool"
                    and r["state"].get("temperature") == 24.0
                    and r["state"].get("swing") == "swing"
                )
                v25 = next(
                    r["timings_us"]
                    for r in comp_1401["candidate_references"]
                    if r["state"].get("mode") == "cool"
                    and r["state"].get("temperature") == 25.0
                    and r["state"].get("swing") == "swing"
                    and r["state"].get("fan") == "low"
                )
                res = ir_profile.match_bundled_manufacturer("Samsung", v24, limit=5, extra_timings_us=[v25])
                self.assertEqual(res["candidates"][0]["device_code"], 90002)
                self.assertTrue(res["candidates"][0]["custom"])
                for cand in res["candidates"][1:]:
                    if cand["device_code"] in (1400, 1401, 1402):
                        self.assertFalse(cand["custom"])

    def test_climate_overlay_fan_only_and_restricted_fan_modes(self):
        import base64

        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        smartir = importlib.import_module("custom_components.smartir")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        loader = importlib.import_module("custom_components.smartir.codes_loader")

        def make_sec(b0, b1lo, b2hi, b3, b4, b5, b6):
            cnt = (
                bin(b0).count("1")
                + bin(b1lo).count("1")
                + bin(b2hi).count("1")
                + sum(bin(x).count("1") for x in (b3, b4, b5, b6))
            )
            cks = (~cnt) & 0xFF
            return [b0, ((cks & 0x0F) << 4) | b1lo, (b2hi << 4) | (cks >> 4), b3, b4, b5, b6]

        def build_timings(sections):
            out = [520, 18000]
            for idx, sec in enumerate(sections):
                if idx > 0:
                    out.append(3000)
                out.extend([3000, 9000])
                for byte in sec:
                    for bit in range(8):
                        out.extend([500, 1500 if (byte >> bit) & 1 else 500])
                out.append(500)
            return out

        signed = lambda seq: [v if i % 2 == 0 else -v for i, v in enumerate(seq)]
        to_b64 = lambda timings: base64.b64encode(bytes(smartir.Helper.lirc2broadlink(timings))).decode("ascii")
        s_hdr_on = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xF0)
        s_hdr_off = make_sec(0x02, 0x2, 0x0, 0x00, 0x00, 0x00, 0xC0)
        s_mid = make_sec(0x01, 0x2, 0x0, 0x00, 0x00, 0x00, 0x00)

        fan_high_timings = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xA, 0x71, 0x80, 0x3B, 0xF0)])
        fan_low_timings = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xA, 0x71, 0x80, 0x35, 0xF0)])
        dry_24_non_auto_fan = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xA, 0x71, 0x80, 0x2B, 0xF0)])
        auto_25_timings = build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xA, 0x71, 0x90, 0x01, 0xF0)])
        off_timings = build_timings([s_hdr_off, s_mid, make_sec(0x01, 0x2, 0xA, 0x71, 0x30, 0x21, 0xC0)])

        profile_90002 = {
            "manufacturer": "Samsung",
            "supportedModels": ["test1"],
            "supportedController": "Broadlink",
            "commandsEncoding": "Base64",
            "minTemperature": 18,
            "maxTemperature": 30,
            "precision": 1,
            "operationModes": ["cool", "dry", "fan_only", "auto"],
            "fanModes": ["auto", "low", "mid", "high"],
            "commands": {
                "off": to_b64(off_timings),
                "cool": {
                    fan: {
                        str(t): to_b64(build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xB, 0x71, (t - 16) << 4, fcode, 0xF0)]))
                        for t in range(18, 31)
                    }
                    for fan, fcode in (("auto", 0x11), ("low", 0x15), ("mid", 0x19), ("high", 0x1B))
                },
                "dry": {
                    "auto": {
                        str(t): to_b64(build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xA, 0x71, (t - 16) << 4, 0x21, 0xF0)]))
                        for t in range(18, 31)
                    }
                },
                "auto": {
                    "auto": {
                        str(t): to_b64(build_timings([s_hdr_on, make_sec(0x01, 0x2, 0xA, 0x71, (t - 16) << 4, 0x01, 0xF0)]))
                        for t in range(18, 31)
                    }
                },
                "fan_only": {
                    "low": to_b64(fan_low_timings),
                    "high": {str(t): to_b64(fan_high_timings) for t in range(18, 31)},
                },
            },
        }

        overlay_90002 = {
            "formatVersion": 1,
            "deviceCode": 90002,
            "createdAt": "2026-12-16T04:23:22+00:00",
            "samples": [
                {"state": {"power": "off"}, "signal": {"timings": signed(off_timings), "modulation": 38000}},
                # HC Tool omits "temperature" for fan_only samples
                {"state": {"power": "on", "mode": "fan_only", "fan": "high"}, "signal": {"timings": signed(fan_high_timings), "modulation": 38000}},
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            custom_dir = cfg / "codes"
            (custom_dir / "climate").mkdir(parents=True)
            (custom_dir / "climate" / "90002.json").write_text(json.dumps(profile_90002), encoding="utf-8")
            ov_dir = cfg / "javis_ir" / "feedback" / "climate"
            ov_dir.mkdir(parents=True)
            (ov_dir / "90002.json").write_text(json.dumps(overlay_90002), encoding="utf-8")

            with patch.object(loader, "CUSTOM_CODES_DIR", custom_dir):
                prof = ir_profile.compile_legacy_profile(str(cfg), 90002)

                async def run_scenario():
                    hass = _FakeHass(cfg)
                    topic = "zigbee2mqtt/0xsam90002"
                    ent = climate_mod.SmartIRClimate(
                        hass,
                        {
                            "name": "Sam90002",
                            "device_code": 90002,
                            "controller_data": topic,
                            "delay": 0,
                            "mqtt": False,
                            "unique_id": "sam90002",
                            "rx_profile": prof,
                            "feedback_mode": "protocol",
                            "tx_guard": 0.0,
                            "stop_wait": 0.0,
                            "rearm_delay": 0.0,
                        },
                        prof["data"],
                    )
                    await ent.async_added_to_hass()

                    # Start in cool 24°C / high
                    await ent.async_set_hvac_mode("cool")
                    await ent.async_set_fan_mode("high")
                    await ent.async_set_temperature(temperature=24.0)
                    self.assertEqual((ent.hvac_mode, ent.target_temperature, ent.fan_mode), ("cool", 24.0, "high"))

                    # 1. Verified overlay RX for fan_only (missing "temperature" key!) must NOT crash
                    ts = int(time.time() * 1000) + 100
                    for cb in tuple(mqtt_mod.subs.get(topic, ())):
                        cb(NS(topic=topic, retain=False, payload=json.dumps({
                            "learned_ir_timings": {"modulation": 38000, "timestamp": ts, "timings": signed(fan_high_timings)}
                        })))
                    self.assertEqual(ent.hvac_mode, "fan_only")
                    self.assertEqual(ent.fan_mode, "high")
                    self.assertIsNone(ent.target_temperature)
                    self.assertEqual(ent.extra_state_attributes.get("last_target_temperature"), 24.0)

                    # 2. Adjusting temperature while already in fan_only does not blast a redundant TX
                    mqtt_mod.published.clear()
                    await ent.async_set_temperature(temperature=26.0)
                    self.assertFalse(any("ir_code_to_send" in payload for _, payload in mqtt_mod.published))
                    self.assertIsNone(ent.target_temperature)

                    # 3. Direct-string fan_only leaf ("low") works for TX without temperature dict
                    await ent.async_set_fan_mode("low")
                    self.assertEqual(ent.fan_mode, "low")
                    self.assertTrue(any("ir_code_to_send" in payload for _, payload in mqtt_mod.published))

                    # 4. Switching back to cool uses the preserved temperature setpoint (26.0)
                    await ent.async_set_hvac_mode("cool")
                    self.assertEqual((ent.hvac_mode, ent.target_temperature), ("cool", 26.0))
                    await ent.async_set_fan_mode("high")

                    # 5. Remote RX switches to dry (even with non-auto fan bit in frame):
                    # clamps fan_mode to "auto" while keeping fan_modes list stable for HA frontend select
                    HAError = sys.modules["homeassistant.exceptions"].HomeAssistantError
                    expected_stable_fans = ["auto", "low", "mid", "high"]
                    for cb in tuple(mqtt_mod.subs.get(topic, ())):
                        cb(NS(topic=topic, retain=False, payload=json.dumps({
                            "learned_ir_timings": {"modulation": 38000, "timestamp": ts + 100, "timings": signed(dry_24_non_auto_fan)}
                        })))
                    self.assertEqual(ent.hvac_mode, "dry")
                    self.assertEqual(ent.fan_modes, expected_stable_fans)
                    self.assertEqual(ent.fan_mode, "auto")
                    self.assertEqual(ent.target_temperature, 24.0)
                    # Attempting to set unsupported fan "high" in dry raises clear error & keeps "auto"
                    with self.assertRaises(HAError):
                        await ent.async_set_fan_mode("high")
                    self.assertEqual(ent.fan_mode, "auto")

                    # 6. Remote RX switches to auto: fan_modes remains stable and fan_mode="auto"
                    for cb in tuple(mqtt_mod.subs.get(topic, ())):
                        cb(NS(topic=topic, retain=False, payload=json.dumps({
                            "learned_ir_timings": {"modulation": 38000, "timestamp": ts + 200, "timings": signed(auto_25_timings)}
                        })))
                    self.assertEqual(ent.hvac_mode, "auto")
                    self.assertEqual(ent.fan_modes, expected_stable_fans)
                    self.assertEqual(ent.fan_mode, "auto")
                    self.assertEqual(ent.target_temperature, 25.0)
                    with self.assertRaises(HAError):
                        await ent.async_set_fan_mode("mid")
                    self.assertEqual(ent.fan_mode, "auto")

                    # 7. Switching dry/auto -> fan_only (high) keeps fan_modes identical (no HA select race)
                    for cb in tuple(mqtt_mod.subs.get(topic, ())):
                        cb(NS(topic=topic, retain=False, payload=json.dumps({
                            "learned_ir_timings": {"modulation": 38000, "timestamp": ts + 300, "timings": signed(fan_high_timings)}
                        })))
                    self.assertEqual(ent.hvac_mode, "fan_only")
                    self.assertEqual(ent.fan_modes, expected_stable_fans)
                    self.assertEqual(ent.fan_mode, "high")

                    await ent.async_will_remove_from_hass()

                    # 7. Restore entity in dry with stale fan_mode="high" / fan_only with temperature=None
                    ent_restore = climate_mod.SmartIRClimate(
                        hass,
                        {
                            "name": "Sam90002Restore",
                            "device_code": 90002,
                            "controller_data": "zigbee2mqtt/0xsam90002r",
                            "delay": 0,
                            "mqtt": False,
                            "unique_id": "sam90002r",
                            "rx_profile": prof,
                            "feedback_mode": "protocol",
                            "tx_guard": 0.0,
                            "stop_wait": 0.0,
                            "rearm_delay": 0.0,
                        },
                        prof["data"],
                    )
                    async def _fake_last_state():
                        return NS(
                            state="dry",
                            attributes={
                                "fan_mode": "high",
                                "temperature": None,
                                "last_target_temperature": 25.0,
                                "last_on_operation": "dry",
                            },
                        )
                    ent_restore.async_get_last_state = _fake_last_state
                    await ent_restore.async_added_to_hass()
                    self.assertEqual(ent_restore.hvac_mode, "dry")
                    self.assertEqual(ent_restore.fan_mode, "auto")
                    self.assertEqual(ent_restore.target_temperature, 25.0)
                    await ent_restore.async_will_remove_from_hass()

                asyncio.run(run_scenario())

    def test_auto_decoder_edge_cases_partial_half_degree_fahrenheit_and_off(self):
        import base64
        import random

        _install_stubs()
        smartir = importlib.import_module("custom_components.smartir")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        ir_auto = importlib.import_module("custom_components.smartir.ir_auto_decoder")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")
        loader = importlib.import_module("custom_components.smartir.codes_loader")

        jitter = lambda seq, seed: [min(65535, max(80, t + random.Random(seed).randint(-50, 50))) for t in seq]

        # 1. Parity glitch immunity (1602 Beko, 1166 Carrier, 1163 Carrier) + Fahrenheit (1163, 1524)
        for code in (1602, 1166, 1163, 1524):
            prof = ir_profile.compile_legacy_profile(str(ROOT), code)
            ad = prof["auto_decoder"]
            self.assertIsNotNone(ad, code)
            refs = prof["candidate_references"]
            cool_ref = next(r for r in refs if r["state"].get("mode") == "cool" and r["state"].get("temperature") is not None)
            res = ir_auto.decode_auto_protocol(jitter(cool_ref["timings_us"], code), ad, prof)
            self.assertIsNotNone(res, code)
            self.assertEqual(res["state"]["mode"], "cool", code)
            self.assertEqual(res["state"]["temperature"], cool_ref["state"]["temperature"], code)
            off_ref = next((r for r in refs if r["state"]["power"] == "off"), None)
            if off_ref is not None:
                res_off = ir_auto.decode_auto_protocol(jitter(off_ref["timings_us"], code + 999), ad, prof)
                self.assertIsNotNone(res_off, (code, "off"))
                self.assertEqual(res_off["state"]["power"], "off", code)

        # 2. Sparse codebook (1087 Hitachi) must preserve temperatures instead of erasing to None
        prof_1087 = ir_profile.compile_legacy_profile(str(ROOT), 1087)
        for idx, ref in enumerate(prof_1087["candidate_references"]):
            if ref["state"]["power"] == "on" and ref["state"]["temperature"] is not None:
                res = ir_auto.decode_auto_protocol(jitter(ref["timings_us"], 1087 + idx), prof_1087["auto_decoder"], prof_1087)
                self.assertIsNotNone(res, ref["number"])
                self.assertEqual(res["state"]["temperature"], ref["state"]["temperature"], ref["number"])

        # 3. Two-pass purity factors 1920 (Aokesi)
        prof_1920 = ir_profile.compile_legacy_profile(str(ROOT), 1920)
        self.assertTrue(prof_1920["auto_decoder"]["summary"]["factored"])
        self.assertEqual(prof_1920["auto_decoder"]["summary"]["fields"]["mode"], "factored")

        # 4. Half-degree non-hardcoded codebooks (1961 AUX, 2380 BAXI) report half_degree=True
        for code in (1961, 2380):
            prof = ir_profile.compile_legacy_profile(str(ROOT), code)
            self.assertTrue(prof["auto_decoder"]["summary"].get("half_degree"), code)
            half_ref = next(
                r for r in prof["candidate_references"]
                if isinstance(r["state"].get("temperature"), float) and r["state"]["temperature"] % 1 == 0.5
            )
            res = ir_auto.decode_auto_protocol(jitter(half_ref["timings_us"], code), prof["auto_decoder"], prof)
            self.assertIsNotNone(res, code)
            self.assertEqual(res["state"]["temperature"], half_ref["state"]["temperature"], code)

        # 5. Synthetic edge cases:
        #    (a) Tiny partial codebook (only 3 ON frames + OFF)
        #    (b) Same-length mode-encoded OFF (mode=7 means OFF, no dedicated power bit) from ANY temp
        #    (c) Different-length stateful OFF without subframe_stride (turning OFF from a DIFFERENT temp)
        def make_frame(bytes_list, *, hdr=(4400, 4400)):
            out = list(hdr)
            for b in bytes_list:
                for bit in range(8):
                    out.extend([520, 1560 if (b >> bit) & 1 else 520])
            out.append(520)
            return out

        to_b64 = lambda timings: base64.b64encode(bytes(smartir.Helper.lirc2broadlink(timings))).decode("ascii")

        def make_state_bytes(mode_n, temp, fan_n, extra=0x00):
            b0, b1, b2 = 0xC3, 0x3C, 0x55
            b3 = ((temp - 16) & 0x0F) << 4 | (fan_n & 0x0F)
            b4 = ((mode_n & 0x07) << 4) | (extra & 0x0F)
            b5 = (b0 ^ b1 ^ b2 ^ b3 ^ b4) & 0xFF
            return [b0, b1, b2, b3, b4, b5]

        # (a) Tiny partial codebook: only 3 cool temperatures + OFF
        partial_refs = [
            {"number": "off", "state": {"power": "off", "mode": None, "fan": None, "temperature": None},
             "timings_us": make_frame(make_state_bytes(7, 24, 0)), "applyable": False},
            {"number": "cool/auto/22", "state": {"power": "on", "mode": "cool", "fan": "auto", "temperature": 22.0},
             "timings_us": make_frame(make_state_bytes(1, 22, 0)), "applyable": True},
            {"number": "cool/auto/24", "state": {"power": "on", "mode": "cool", "fan": "auto", "temperature": 24.0},
             "timings_us": make_frame(make_state_bytes(1, 24, 0)), "applyable": True},
            {"number": "cool/auto/26", "state": {"power": "on", "mode": "cool", "fan": "auto", "temperature": 26.0},
             "timings_us": make_frame(make_state_bytes(1, 26, 0)), "applyable": True},
        ]
        ad_partial = ir_auto.compile_auto_decoder(partial_refs)
        self.assertIsNotNone(ad_partial)
        self.assertEqual(ir_auto.decode_auto_protocol(jitter(partial_refs[2]["timings_us"], 11), ad_partial)["state"]["temperature"], 24.0)
        self.assertEqual(ir_auto.decode_auto_protocol(jitter(partial_refs[0]["timings_us"], 12), ad_partial)["state"]["power"], "off")

        # (b) Same-length mode-encoded OFF (mode=7, no dedicated power bit): OFF learned at 24C, pressed from 28C/high
        mode_off_refs = [
            {"number": "off", "state": {"power": "off", "mode": None, "fan": None, "temperature": None},
             "timings_us": make_frame(make_state_bytes(7, 24, 0)), "applyable": False},
        ]
        for mname, mcode in (("cool", 1), ("heat", 2), ("dry", 4)):
            for fname, fcode in (("auto", 0), ("low", 1), ("high", 3)):
                for t in range(18, 29):
                    mode_off_refs.append({
                        "number": f"{mname}/{fname}/{t}",
                        "state": {"power": "on", "mode": mname, "fan": fname, "temperature": float(t)},
                        "timings_us": make_frame(make_state_bytes(mcode, t, fcode)),
                        "applyable": True,
                    })
        ad_mode_off = ir_auto.compile_auto_decoder(mode_off_refs)
        self.assertIsNotNone(ad_mode_off)
        off_from_28_high = jitter(make_frame(make_state_bytes(7, 28, 3)), 44)
        res_off_28 = ir_auto.decode_auto_protocol(off_from_28_high, ad_mode_off)
        self.assertIsNotNone(res_off_28)
        self.assertEqual(res_off_28["state"]["power"], "off")

        # (c) Different-length stateful OFF without subframe_stride (4-byte OFF vs 6-byte ON):
        # OFF learned at 24C, pressed from 28C (changes temp nibble + checksum byte)
        def make_short_off(temp):
            b0, b1 = 0xC3, 0x3C
            b2 = 0xF0 | ((temp - 16) & 0x0F)
            b3 = (b0 ^ b1 ^ b2) & 0xFF
            return make_frame([b0, b1, b2, b3])

        diff_off_refs = [
            {"number": "off", "state": {"power": "off", "mode": None, "fan": None, "temperature": None},
             "timings_us": make_short_off(24), "applyable": False},
            *mode_off_refs[1:],
        ]
        ad_diff_off = ir_auto.compile_auto_decoder(diff_off_refs)
        self.assertIsNotNone(ad_diff_off)
        res_diff_off_28 = ir_auto.decode_auto_protocol(jitter(make_short_off(28), 55), ad_diff_off)
        self.assertIsNotNone(res_diff_off_28)
        self.assertEqual(res_diff_off_28["state"]["power"], "off")
        # Foreign frame with same length as short OFF (wrong vendor prefix) MUST be rejected!
        foreign_same_len = make_frame([0x12, 0x34, 0xF8, 0xDE])
        self.assertIsNone(ir_auto.decode_auto_protocol(foreign_same_len, ad_diff_off))

        # (d) Climate entity enables 0.5C step automatically when auto_decoder detects half_degree
        half_profile = {
            "manufacturer": "HalfBrand",
            "supportedModels": ["HB-05"],
            "supportedController": "Broadlink",
            "commandsEncoding": "Base64",
            "minTemperature": 18,
            "maxTemperature": 22,
            "precision": 1,  # omitted/integer precision in JSON despite 0.5C keys
            "operationModes": ["cool"],
            "fanModes": ["auto"],
            "commands": {
                "off": to_b64(make_frame([0xA1, 0x5E, 0x00, 0xFF, 0x00, 0x00])),
                "cool": {
                    "auto": {
                        format(t / 2.0, "g"): to_b64(make_frame([0xA1, 0x5E, t, t ^ 0xFF, 0x11, 0xEE]))
                        for t in range(36, 45)
                    }
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "codes"
            (custom_dir / "climate").mkdir(parents=True)
            (custom_dir / "climate" / "95002.json").write_text(json.dumps(half_profile), encoding="utf-8")
            with patch.object(loader, "CUSTOM_CODES_DIR", custom_dir):
                prof_hb = ir_profile.compile_legacy_profile(tmp, 95002)
                self.assertTrue(prof_hb["auto_decoder"]["summary"].get("half_degree"))
                hass = _FakeHass(ROOT)
                ent = climate_mod.SmartIRClimate(
                    hass,
                    {
                        "name": "HalfAC",
                        "device_code": 95002,
                        "controller_data": "zigbee2mqtt/0xhalf",
                        "delay": 0,
                        "mqtt": False,
                        "unique_id": "hb95002",
                        "rx_profile": prof_hb,
                        "feedback_mode": "protocol",
                    },
                    prof_hb["data"],
                )
                self.assertEqual(ent.target_temperature_step, 0.5)

    def test_zs06_pause_safeguards_idempotent_unpause_and_stale_warning(self):
        _install_stubs()
        HAError = sys.modules["homeassistant.exceptions"].HomeAssistantError
        smartir = importlib.import_module("custom_components.smartir")
        cf = importlib.import_module("custom_components.smartir.config_flow")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        zs06_mod = importlib.import_module("custom_components.smartir.zs06")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        async def scenario():
            hass = _FakeHass(ROOT)
            await smartir.async_setup(hass, {})

            # 1. Default timeout is 120s
            validated = smartir.SET_FEEDBACK_PAUSE_SCHEMA({"controller_data": "zigbee2mqtt/0xany", "paused": True})
            self.assertEqual(validated["timeout"], 120.0)

            # 2. Idempotent unpause (paused=False) when controller does not exist succeeds without raising
            await hass.services.async_call(
                "smartir", "set_feedback_pause", {"controller_data": "zigbee2mqtt/0xmissing", "paused": False}
            )
            await hass.services.async_call(
                "smartir", "set_feedback_pause", {"entity_id": "climate.missing", "paused": False}
            )
            # paused=True on missing controller still raises
            with self.assertRaises(HAError):
                await hass.services.async_call(
                    "smartir", "set_feedback_pause", {"controller_data": "zigbee2mqtt/0xmissing", "paused": True}
                )

            # 3. Track pause_started_at, pause_renewals, attributes, OptionsFlow hint, and stale warning
            prof = ir_profile.compile_legacy_profile(str(ROOT), 1000)
            ent = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "PauseTestAC",
                    "device_code": 1000,
                    "controller_data": "zigbee2mqtt/0xpause_diag",
                    "delay": 0,
                    "mqtt": False,
                    "unique_id": "pause_diag",
                    "rx_profile": prof,
                    "feedback_mode": "protocol",
                },
                prof["data"],
            )
            await ent.async_added_to_hass()
            ctrl = ent._controller

            await ctrl.async_set_feedback_pause(True, timeout=60)
            self.assertIsNotNone(ctrl.pause_started_at)
            self.assertEqual(ctrl.pause_renewals, 0)
            self.assertEqual(ent.extra_state_attributes["feedback_pause_started_at"], ctrl.pause_started_at)
            self.assertEqual(ent.extra_state_attributes["feedback_pause_renewals"], 0)

            # Renewing increments pause_renewals without overwriting pause_started_at
            orig_started = ctrl.pause_started_at
            await ctrl.async_set_feedback_pause(True, timeout=60)
            self.assertEqual(ctrl.pause_started_at, orig_started)
            self.assertEqual(ctrl.pause_renewals, 1)

            # Simulate pause held > PAUSE_STALE_WARN_SECONDS -> logs warning
            ctrl._pause_started_mono -= zs06_mod.PAUSE_STALE_WARN_SECONDS + 5
            with patch.object(zs06_mod._LOGGER, "warning") as mock_warn:
                await ctrl.async_set_feedback_pause(True, timeout=60)
                self.assertEqual(ctrl.pause_renewals, 2)
                self.assertTrue(mock_warn.called)

            # OptionsFlow pause_status mentions renewal count
            entry = NS(
                entry_id="entry_pdiag",
                unique_id="zigbee2mqtt/0xpause_diag",
                data={
                    "kind": "climate",
                    "name": "PauseTestAC",
                    "device_code": 1000,
                    "controller_data": "zigbee2mqtt/0xpause_diag",
                    "feedback_mode": "protocol",
                },
                options={},
            )
            hass._entries.append(entry)
            flow = cf.SmartIRConfigFlow.async_get_options_flow(entry)
            flow.hass = hass
            flow.handler = entry.entry_id
            form = await flow.async_step_init()
            self.assertIn("renewed 2", form["description_placeholders"]["pause_status"])

            # Resume clears pause diagnostics
            await ctrl.async_set_feedback_pause(False)
            self.assertIsNone(ctrl.pause_started_at)
            self.assertEqual(ctrl.pause_renewals, 0)
            self.assertIsNone(ent.extra_state_attributes["feedback_pause_started_at"])
            self.assertEqual(ent.extra_state_attributes["feedback_pause_renewals"], 0)
            await ent.async_will_remove_from_hass()

        asyncio.run(scenario())

        # Offline auto-decoder diagnostic CLI helper
        import diagnose_auto_decoder

        report_1602 = diagnose_auto_decoder.diagnose_codebook(device_code=1602, jitter_us=50)
        self.assertEqual(report_1602["active_decoder"], "auto_inferred")
        self.assertTrue(report_1602["auto_decoder_summary"]["factored"])
        self.assertEqual(report_1602["auto_roundtrip"]["accuracy"], 1.0)

    def test_broadlink_lut_and_matching_cache_invalidation(self):
        import base64

        _install_stubs()
        b2t = importlib.import_module("custom_components.smartir.broadlink2tuya")
        loader = importlib.import_module("custom_components.smartir.codes_loader")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        # 1. LUT decode_broadlink_bytes matches get_raw_from_broadlink across bundled packets + extended pulse
        for code in (1000, 1026, 1688, 1064):
            src = json.loads(loader.load_codebook_text("climate", code))
            for _, _, b64 in ir_profile._codebook_leaves(src["commands"]):
                if not isinstance(b64, str):
                    continue
                pkt = base64.b64decode(b64)
                self.assertEqual(b2t.decode_broadlink_bytes(pkt), b2t.get_raw_from_broadlink(pkt.hex()))
                break
        ext_pkt = b"\x26\x00\x05\x00\x10\x00\x02\x20\x30"
        self.assertEqual(b2t.decode_broadlink_bytes(ext_pkt), b2t.get_raw_from_broadlink(ext_pkt.hex()))

        # 2. Cold vs warm matching identical & stat-based cache invalidates when custom file added/modified
        ir_profile.clear_match_cache()
        comp = ir_profile.compile_broadlink_codebook(1688)
        m28 = next(r["timings_us"] for r in comp["candidate_references"] if r["number"] == "cool/auto/28")
        cold_res = ir_profile.match_bundled_manufacturer("Mitsubishi Heavy", m28, limit=5)
        warm_res = ir_profile.match_bundled_manufacturer("Mitsubishi Heavy", m28, limit=5)
        self.assertEqual(cold_res, warm_res)
        self.assertEqual(cold_res["candidates"][0]["device_code"], 1688)

        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "codes"
            (custom_dir / "climate").mkdir(parents=True)
            with patch.object(loader, "CUSTOM_CODES_DIR", custom_dir):
                loader.clear_catalog_cache()
                ir_profile.clear_match_cache()
                cat1 = loader.list_climate_catalog()
                self.assertFalse(any(c["device_code"] == 99123 for c in cat1))

                custom_path = custom_dir / "climate" / "99123.json"
                payload = json.loads(loader.load_codebook_text("climate", 1688))
                payload["supportedModels"] = ["Custom-MHI-V1"]
                custom_path.write_text(json.dumps(payload), encoding="utf-8")

                cat2 = loader.list_climate_catalog()
                custom_entry = next((c for c in cat2 if c["device_code"] == 99123), None)
                self.assertIsNotNone(custom_entry)
                self.assertTrue(custom_entry["custom"])
                res_custom = ir_profile.match_bundled_manufacturer("Mitsubishi Heavy", m28, limit=5)
                self.assertEqual(res_custom["candidates"][0]["device_code"], 99123)

                # Modify file on disk (different size & mtime) -> cache invalidates automatically
                payload["supportedModels"] = ["Custom-MHI-V2-Updated"]
                time.sleep(0.01)
                custom_path.write_text(json.dumps(payload), encoding="utf-8")
                cat3 = loader.list_climate_catalog()
                updated = next(c for c in cat3 if c["device_code"] == 99123)
                self.assertEqual(updated["models"], ("Custom-MHI-V2-Updated",))

    def test_config_flow_progress_2step_and_vietnamese_translations(self):
        _install_stubs()
        cf = importlib.import_module("custom_components.smartir.config_flow")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        strings = json.loads((ROOT / "custom_components" / "smartir" / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((ROOT / "custom_components" / "smartir" / "translations" / "en.json").read_text(encoding="utf-8"))
        vi = json.loads((ROOT / "custom_components" / "smartir" / "translations" / "vi.json").read_text(encoding="utf-8"))

        def _key_shape(obj):
            if isinstance(obj, dict):
                return {k: _key_shape(v) for k, v in obj.items()}
            return type(obj).__name__

        self.assertEqual(_key_shape(strings), _key_shape(en))
        self.assertEqual(_key_shape(strings), _key_shape(vi))
        self.assertEqual(
            set(strings["config"]["progress"]),
            {"capturing_step1", "matching_step1", "capturing_step2", "matching_step2", "matching_easyiot"},
        )
        self.assertEqual(
            set(strings["selector"]),
            {
                "controller_type",
                "setup_mode",
                "easyiot_capture_action",
                "feedback_mode",
                "capture_second_action",
                "review_action",
            },
        )
        self.assertNotIn("already exist", vi["config"]["abort"]["single_instance_allowed"])
        self.assertNotIn("already configured", vi["config"]["abort"]["already_configured"])
        self.assertNotIn("Controller topic cannot change", vi["options"]["error"]["invalid_profile_or_controller"])

        prof_1688 = ir_profile.compile_legacy_profile(str(ROOT), 1688)
        m28 = next(r["timings_us"] for r in prof_1688["candidate_references"] if r["number"] == "cool/auto/28")
        m29 = next(r["timings_us"] for r in prof_1688["candidate_references"] if r["number"] == "cool/auto/29")
        signed = lambda seq: [v if i % 2 == 0 else -v for i, v in enumerate(seq)]

        async def scenario():
            hass = _FakeHass(ROOT)
            tasks = []
            hass.async_create_task = lambda coro: (t := asyncio.create_task(coro), tasks.append(t))[0]

            flow = cf.SmartIRConfigFlow()
            flow.hass = hass
            flow.flow_id = "flow_progress_test"
            flow.async_show_progress = lambda **kw: {"type": "show_progress", **kw}
            flow.async_show_progress_done = lambda **kw: {"type": "show_progress_done", **kw}

            await flow.async_step_climate({"manufacturer": "Mitsubishi Heavy"})
            # Wait for background warm-up task if scheduled
            if tasks:
                await asyncio.gather(*tasks)
                tasks.clear()

            # Error path in Step 1 progress
            with patch.object(cf, "capture_profile", side_effect=TimeoutError("timeout")):
                p1 = await flow.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xprog"})
                self.assertEqual(p1["type"], "show_progress")
                self.assertEqual(p1["progress_action"], "capturing_step1")
                await p1["progress_task"]
                done_err1 = await flow.async_step_climate_capture_wait()
                self.assertEqual(done_err1, {"type": "show_progress_done", "next_step_id": "climate_capture"})
                retry_form = await flow.async_step_climate_capture()
                self.assertEqual(retry_form["errors"]["base"], "capture_failed")

            # Happy 2-phase Step 1 progress -> climate_capture_second shows top_match
            with patch.object(cf, "capture_profile", return_value={"modulation": 38000, "timings": signed(m28), "timestamp": int(time.time() * 1000)}):
                p1_cap = await flow.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xprog"})
                self.assertEqual(p1_cap["progress_action"], "capturing_step1")
                await p1_cap["progress_task"]
                p1_match = await flow.async_step_climate_capture_wait()
                self.assertEqual(p1_match["type"], "show_progress")
                self.assertEqual(p1_match["progress_action"], "matching_step1")
                self.assertEqual(p1_match["description_placeholders"]["pulses"], str(len(m28)))
                await p1_match["progress_task"]
                done1 = await flow.async_step_climate_capture_wait()
                self.assertEqual(done1, {"type": "show_progress_done", "next_step_id": "climate_capture_second"})

            step2_form = await flow.async_step_climate_capture_second()
            self.assertEqual(step2_form["step_id"], "climate_capture_second")
            self.assertIn("#1688", step2_form["description_placeholders"]["top_match"])

            # Error path in Step 2 progress
            with patch.object(cf, "capture_profile", side_effect=TimeoutError("timeout")):
                p2_err = await flow.async_step_climate_capture_second({"action": "capture_temp_up"})
                self.assertEqual(p2_err["progress_action"], "capturing_step2")
                await p2_err["progress_task"]
                done_err2 = await flow.async_step_climate_capture_second_wait()
                self.assertEqual(done_err2, {"type": "show_progress_done", "next_step_id": "climate_capture_second"})
                step2_retry = await flow.async_step_climate_capture_second()
                self.assertEqual(step2_retry["errors"]["base"], "capture_failed")

            # Happy 2-phase Step 2 progress -> climate_code shows confirmed Δ+ top_match
            with patch.object(cf, "capture_profile", return_value={"modulation": 38000, "timings": signed(m29), "timestamp": int(time.time() * 1000)}):
                p2_cap = await flow.async_step_climate_capture_second({"action": "capture_temp_up"})
                self.assertEqual(p2_cap["progress_action"], "capturing_step2")
                await p2_cap["progress_task"]
                p2_match = await flow.async_step_climate_capture_second_wait()
                self.assertEqual(p2_match["type"], "show_progress")
                self.assertEqual(p2_match["progress_action"], "matching_step2")
                await p2_match["progress_task"]
                done2 = await flow.async_step_climate_capture_second_wait()
                self.assertEqual(done2, {"type": "show_progress_done", "next_step_id": "climate_code"})

            code_form = await flow.async_step_climate_code()
            self.assertEqual(code_form["step_id"], "climate_code")
            self.assertIn("#1688", code_form["description_placeholders"]["top_match"])
            self.assertIn("Δ+", code_form["description_placeholders"]["top_match"])

        asyncio.run(scenario())

    def test_easyiot_catalog_and_protocol(self):
        _install_stubs()
        easyiot = importlib.import_module("custom_components.smartir.easyiot")

        easyiot.clear_easyiot_catalog_cache()
        catalog = easyiot.load_easyiot_ac_catalog()
        self.assertEqual(len(catalog), 227)

        covered = set()
        for entry in catalog:
            for start, end in entry["ranges"]:
                covered.update(range(start, end + 1))
        self.assertEqual(covered, set(range(1355)))

        # Verify Daikin 0360 -> 0168, Chigo 0082 -> 0052, Excel G/H tail, overlap 1082, merged brands
        daikin_codes = easyiot.list_easyiot_brand_codes("Daikin")
        self.assertEqual(len(daikin_codes), 30)
        self.assertEqual(
            daikin_codes[0],
            {
                "brand": "Daikin",
                "code": "0360",
                "hass_code": "0168",
                "full_code": "8001016800e8",
                "code_matching": "0689016800e6",
            },
        )

        chigo_matches = easyiot.lookup_kfid("0052")
        self.assertEqual(len(chigo_matches), 1)
        self.assertEqual(chigo_matches[0]["brand"], "Chigo")
        self.assertEqual(chigo_matches[0]["code"], "0082")
        self.assertEqual(chigo_matches[0]["full_code"], "8001005200d3")
        self.assertEqual(chigo_matches[0]["code_matching"], "0689005200dd")

        self.assertEqual([m["brand"] for m in easyiot.lookup_kfid("043a")], ["VIOMI", "Soyea"])  # 1082
        self.assertEqual(easyiot.lookup_kfid("04fa")[0]["brand"], "MUSEEN")  # 1274
        self.assertEqual(easyiot.lookup_kfid("054a")[0]["brand"], "DOMETIC")  # 1354
        for merged, expected_len in (
            ("Funiki", 10),
            ("TICA", 11),
            ("TECO", 8),
            ("Electra", 8),
            ("Blue Star", 11),
            ("Pascmio", 7),
            ("Panwosoci", 7),
        ):
            self.assertEqual(len(easyiot.list_easyiot_brand_codes(merged)), expected_len)

        # Protocol framing & response parsing
        self.assertEqual(easyiot.build_create_ac_command("0168"), "8001016800e8")
        self.assertEqual(easyiot.build_match_ac_command(), "810100000080")
        self.assertEqual(easyiot.build_feedback_enable_command(True), "820100000083")
        self.assertEqual(easyiot.build_feedback_enable_command(False), "820000000082")
        self.assertEqual(easyiot.build_sync_state_command(0x02, 0x08), "8f0102080084")

        ok_parsed = easyiot.parse_response_frame("0689016800e6")
        self.assertEqual(ok_parsed["type"], "ok")
        self.assertEqual(ok_parsed["kfid_hex"], "0168")
        self.assertEqual(ok_parsed["code"], "0360")

        err_parsed = easyiot.parse_response_frame("06e0ee000008")
        self.assertEqual(err_parsed["type"], "error")
        self.assertEqual(err_parsed["error_code"], "ee")

        status_frame = easyiot.build_frame(0x08, 0x00, 0x01, 0x08, 0x02)  # ON, cool, 24C, mid
        status_parsed = easyiot.parse_response_frame(status_frame)
        self.assertEqual(
            status_parsed,
            {"type": "ac_status", "power_idx": 0, "mode_idx": 1, "temp_idx": 8, "fan_idx": 2, "raw": status_frame},
        )
        self.assertIsNone(easyiot.parse_response_frame("0800010802ff"))  # bad XOR

        # Concatenated 6-byte frames observed on real ZB-IR01 hardware
        concat = easyiot.parse_response_frames("08000109020206890000008f")
        self.assertEqual(len(concat), 2)
        self.assertEqual(concat[0]["type"], "ac_status")
        self.assertEqual((concat[0]["temp_idx"], concat[0]["fan_idx"]), (9, 2))
        self.assertEqual((concat[1]["type"], concat[1]["kfid_hex"]), ("ok", "0000"))

        concat_match = easyiot.parse_response_frames("0689016800e6080001090202")
        self.assertEqual(len(concat_match), 2)
        self.assertEqual((concat_match[0]["type"], concat_match[0]["kfid_hex"]), ("ok", "0168"))
        self.assertEqual(concat_match[1]["type"], "ac_status")
        self.assertEqual(easyiot.parse_response_frames("080001090202ff"), [])

    def test_easyiot_unified_config_flow_and_manual_paths(self):
        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        cf = importlib.import_module("custom_components.smartir.config_flow")
        easyiot = importlib.import_module("custom_components.smartir.easyiot")

        async def scenario():
            hass = _FakeHass(ROOT)
            tasks = []
            hass.async_create_task = lambda coro: (t := asyncio.create_task(coro), tasks.append(t))[0]
            known_states = {
                "sensor.0xeasy1_last_received_command": NS(state="unknown"),
                "sensor.0xzs06_learned_ir_code": NS(state="unknown"),
            }
            hass.states = NS(get=lambda eid: known_states.get(eid))

            # 1. Auto-detect failure for unknown topic
            flow_unknown = cf.SmartIRConfigFlow()
            flow_unknown.hass = hass
            err_form = await flow_unknown.async_step_climate(
                {"controller_data": "zigbee2mqtt/0xunknown", "controller_type": "auto", "setup_mode": "match"}
            )
            self.assertEqual(err_form["step_id"], "climate")
            self.assertEqual(err_form["errors"]["base"], "controller_type_unknown")

            # 2. Auto-detect ZB-IR01 + progress matching -> code -> test -> change_code -> save
            mqtt_mod.published.clear()
            flow = cf.SmartIRConfigFlow()
            flow.hass = hass
            flow.flow_id = "flow_easyiot_match"
            flow.async_show_progress = lambda **kw: {"type": "show_progress", **kw}
            flow.async_show_progress_done = lambda **kw: {"type": "show_progress_done", **kw}

            cap_form = await flow.async_step_climate(
                {"controller_data": "zigbee2mqtt/0xeasy1/set", "controller_type": "auto", "setup_mode": "match"}
            )
            self.assertEqual(cap_form["step_id"], "climate_capture")
            self.assertEqual(flow._controller_type, "easyiot")
            self.assertEqual(flow._hub["controller_data"], "zigbee2mqtt/0xeasy1")

            prog = await flow.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xeasy1", "action": "match"})
            self.assertEqual(prog["type"], "show_progress")
            self.assertEqual(prog["progress_action"], "matching_easyiot")
            await asyncio.sleep(0)
            # Retained frame must be ignored, then live 0689016800e6 resolves matching
            for cb in tuple(mqtt_mod.subs.get("zigbee2mqtt/0xeasy1", ())):
                cb(NS(topic="zigbee2mqtt/0xeasy1", payload='{"last_received_command":"0689005200dd"}', retain=True))
                cb(NS(topic="zigbee2mqtt/0xeasy1", payload='{"last_received_command":"0689016800e6"}', retain=False))
            await prog["progress_task"]
            done = await flow.async_step_climate_capture_wait()
            self.assertEqual(done, {"type": "show_progress_done", "next_step_id": "climate_code"})
            self.assertTrue(any(p == ("zigbee2mqtt/0xeasy1/set", {"send_command": "810100000080"}) for p in mqtt_mod.published))

            code_form = await flow.async_step_climate_code()
            self.assertEqual(code_form["step_id"], "climate_code")
            self.assertIn("0360 (0168)", code_form["description_placeholders"]["top_match"])

            review_form = await flow.async_step_climate_code({"device_code": "0168"})
            self.assertEqual(review_form["step_id"], "climate_review")
            self.assertEqual(set(review_form["data_schema"].schema), {"name", "controller_data", "feedback_mode", "action"})

            mqtt_mod.published.clear()
            tested_on = await flow.async_step_climate_review(
                {"name": "Daikin AC", "controller_data": "zigbee2mqtt/0xeasy1", "feedback_mode": "native", "action": "test_on"}
            )
            self.assertEqual(tested_on["step_id"], "climate_review")
            self.assertEqual(
                mqtt_mod.published,
                [
                    ("zigbee2mqtt/0xeasy1/set", {"send_command": "8001016800e8"}),
                    ("zigbee2mqtt/0xeasy1/set", {"send_command": "860100000087"}),
                ],
            )
            mqtt_mod.published.clear()
            await flow.async_step_climate_review(
                {"name": "Daikin AC", "controller_data": "zigbee2mqtt/0xeasy1", "feedback_mode": "native", "action": "test_off"}
            )
            self.assertEqual(
                mqtt_mod.published,
                [("zigbee2mqtt/0xeasy1/set", {"send_command": "860100010086"})],
            )

            # Switch to another code of Daikin via change_code
            back_to_code = await flow.async_step_climate_review(
                {"name": "Daikin AC", "controller_data": "zigbee2mqtt/0xeasy1", "feedback_mode": "native", "action": "change_code"}
            )
            self.assertEqual(back_to_code["step_id"], "climate_code")
            await flow.async_step_climate_code({"device_code": "0169"})
            created = await flow.async_step_climate_review(
                {"name": "Daikin AC", "controller_data": "zigbee2mqtt/0xeasy1", "feedback_mode": "native", "action": "save"}
            )
            self.assertEqual(created["type"], "create_entry")
            self.assertEqual(created["data"]["controller_type"], "easyiot")
            self.assertEqual(created["data"]["device_code"], 9999)
            self.assertEqual(created["data"]["model"], "0169")
            self.assertEqual(created["data"]["manufacturer"], "Daikin")
            self.assertEqual(created["data"]["controller_data"], "zigbee2mqtt/0xeasy1")
            self.assertTrue(created["data"]["feedback"])

            # 3. Matching error (06e0ee000008) -> fallback to manual brand -> unlisted or listed kfid
            flow_err = cf.SmartIRConfigFlow()
            flow_err.hass = hass
            await flow_err.async_step_climate(
                {"controller_data": "zigbee2mqtt/0xeasy2", "controller_type": "easyiot", "setup_mode": "match"}
            )
            with patch.object(cf, "async_match_ac", side_effect=sys.modules["homeassistant.exceptions"].HomeAssistantError("timeout")):
                retry = await flow_err.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xeasy2", "action": "match"})
                self.assertEqual(retry["errors"]["base"], "easyiot_match_failed")
            brand_step = await flow_err.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xeasy2", "action": "manual"})
            self.assertEqual(brand_step["step_id"], "climate_brand")
            code_step = await flow_err.async_step_climate_brand({"manufacturer": "Gree"})
            self.assertEqual(code_step["step_id"], "climate_code")
            await flow_err.async_step_climate_code({"device_code": "0000"})
            created2 = await flow_err.async_step_climate_review(
                {"name": "Gree AC", "controller_data": "zigbee2mqtt/0xeasy2", "feedback_mode": "off", "action": "save"}
            )
            self.assertEqual(created2["type"], "create_entry")
            self.assertFalse(created2["data"]["feedback"])

            # 4. Unlisted kfid (068906000089 -> 1536) remains selectable & savable
            flow_unlisted = cf.SmartIRConfigFlow()
            flow_unlisted.hass = hass
            await flow_unlisted.async_step_climate(
                {"controller_data": "zigbee2mqtt/0xeasy3", "controller_type": "easyiot", "setup_mode": "match"}
            )
            with patch.object(cf, "async_match_ac", return_value={"kfid_hex": "0600", "kfid_dec": 1536, "code": "1536", "matches": []}):
                unlisted_code = await flow_unlisted.async_step_climate_capture({"controller_data": "zigbee2mqtt/0xeasy3", "action": "match"})
            self.assertEqual(unlisted_code["step_id"], "climate_code")
            await flow_unlisted.async_step_climate_code({"device_code": "0600"})
            created3 = await flow_unlisted.async_step_climate_review(
                {"name": "Unlisted AC", "controller_data": "zigbee2mqtt/0xeasy3", "feedback_mode": "native", "action": "save"}
            )
            self.assertEqual(created3["data"]["model"], "0600")
            self.assertEqual(created3["data"]["manufacturer"], "Custom / Unlisted")

            # 5. Unified manual setup flow for UFO-R4Z (zs06)
            flow_zs = cf.SmartIRConfigFlow()
            flow_zs.hass = hass
            zs_brand = await flow_zs.async_step_climate(
                {"controller_data": "zigbee2mqtt/0xzs06", "controller_type": "auto", "setup_mode": "manual"}
            )
            self.assertEqual(zs_brand["step_id"], "climate_brand")
            self.assertEqual(flow_zs._controller_type, "zs06")
            zs_code = await flow_zs.async_step_climate_brand({"manufacturer": "Mitsubishi Heavy"})
            self.assertEqual(zs_code["step_id"], "climate_code")
            zs_rev = await flow_zs.async_step_climate_code({"device_code": 1688})
            self.assertEqual(zs_rev["step_id"], "climate_review")

        asyncio.run(scenario())

    def test_easyiot_runtime_options_and_legacy_yaml(self):
        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        smartir = importlib.import_module("custom_components.smartir")
        cf = importlib.import_module("custom_components.smartir.config_flow")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        easyiot = importlib.import_module("custom_components.smartir.easyiot")

        async def scenario():
            # 1. Config Entry setup -> 9999.json -> TX & RX feedback
            entry = NS(
                entry_id="easyiot_entry_1",
                unique_id="zigbee2mqtt/0xeasy_run",
                data={
                    "kind": "climate",
                    "name": "Living Daikin",
                    "controller_type": "easyiot",
                    "device_code": 9999,
                    "model": "0168",
                    "manufacturer": "Daikin",
                    "controller_data": "zigbee2mqtt/0xeasy_run",
                    "feedback_mode": "native",
                    "feedback": True,
                    "delay": 0.0,
                },
                options={},
                async_on_unload=lambda cb: None,
                add_update_listener=lambda fn: (lambda: None),
            )
            hass = _FakeHass(ROOT, entries=[entry])
            self.assertTrue(await smartir.async_setup_entry(hass, entry))
            stored = hass.data[smartir.DOMAIN][entry.entry_id]
            self.assertEqual(stored["controller_type"], "easyiot")

            added = []
            await climate_mod.async_setup_entry(hass, entry, added.extend)
            ent = added[0]
            mqtt_mod.published.clear()
            await ent.async_added_to_hass()
            self.assertEqual(
                mqtt_mod.published,
                [
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "8001016800e8"}),
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "820100000083"}),
                ],
            )
            self.assertIn("zigbee2mqtt/0xeasy_run", mqtt_mod.subs)

            # Retained 0x08 status must be ignored
            mqtt_mod.published.clear()
            status_cool_24 = easyiot.build_frame(0x08, 0x00, 0x01, 0x08, 0x02)
            for cb in tuple(mqtt_mod.subs.get("zigbee2mqtt/0xeasy_run", ())):
                await cb(NS(topic="zigbee2mqtt/0xeasy_run", payload=json.dumps({"last_received_command": status_cool_24}), retain=True))
            self.assertEqual(ent.hvac_mode, "off")

            # Live 0x08 status updates HA entity & sends 8f01 sync commands
            for cb in tuple(mqtt_mod.subs.get("zigbee2mqtt/0xeasy_run", ())):
                await cb(NS(topic="zigbee2mqtt/0xeasy_run", payload=json.dumps({"last_received_command": status_cool_24}), retain=False))
            self.assertEqual(ent.hvac_mode, "cool")
            self.assertEqual(ent.target_temperature, 24)
            self.assertEqual(ent.fan_mode, "mid")
            self.assertEqual(ent.extra_state_attributes["state_source"], "remote_rx")
            self.assertEqual(ent.extra_state_attributes["controller_type"], "easyiot")
            self.assertEqual(ent.extra_state_attributes["model"], "0168")
            self.assertEqual(
                mqtt_mod.published,
                [
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "8f010000008e"}),
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "8f010101008e"}),
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "8f0102080084"}),
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "8f0104020088"}),
                ],
            )

            # TX command sends to .../set
            mqtt_mod.published.clear()
            await ent.async_set_temperature(temperature=25)
            self.assertEqual(
                mqtt_mod.published,
                [("zigbee2mqtt/0xeasy_run/set", {"send_command": "86010209008c"})],
            )

            # Concatenated 24-hex frame (0x08 + 0x06) still updates entity state
            mqtt_mod.published.clear()
            for cb in tuple(mqtt_mod.subs.get("zigbee2mqtt/0xeasy_run", ())):
                await cb(
                    NS(
                        topic="zigbee2mqtt/0xeasy_run",
                        payload=json.dumps({"last_received_command": "08000109020206890000008f"}),
                        retain=False,
                    )
                )
            self.assertEqual(ent.hvac_mode, "cool")
            self.assertEqual(ent.target_temperature, 25)
            self.assertEqual(ent.fan_mode, "mid")

            # set_controller awaits MQTT readiness and skips publish if MQTT client is not ready
            mqtt_mod.published.clear()
            async def _mqtt_not_ready(_h):
                return False

            with patch.object(mqtt_mod, "async_wait_for_mqtt_client", side_effect=_mqtt_not_ready) as wait_mock:
                await climate_mod.set_controller(ent)
                wait_mock.assert_called_once_with(hass)
            self.assertEqual(mqtt_mod.published, [])

            # 2. OptionsFlow updates model & feedback_mode="off", rejects topic change
            opt_flow = cf.SmartIRConfigFlow.async_get_options_flow(entry)
            opt_flow.hass = hass
            opt_flow.handler = entry.entry_id
            opt_form = await opt_flow.async_step_init()
            self.assertEqual(opt_form["type"], "form")
            bad_opt = await opt_flow.async_step_init(
                {
                    "name": "Living Daikin",
                    "model": "0169",
                    "controller_data": "zigbee2mqtt/0xother",
                    "feedback_mode": "off",
                    "delay": 0.2,
                }
            )
            self.assertEqual(bad_opt["errors"]["base"], "invalid_profile_or_controller")
            good_opt = await opt_flow.async_step_init(
                {
                    "name": "Living Daikin",
                    "model": "0052",
                    "controller_data": "zigbee2mqtt/0xeasy_run",
                    "feedback_mode": "off",
                    "delay": 0.0,
                }
            )
            self.assertEqual(good_opt["type"], "create_entry")
            self.assertEqual(good_opt["data"]["model"], "0052")
            self.assertEqual(good_opt["data"]["manufacturer"], "Chigo")
            self.assertFalse(good_opt["data"]["feedback"])

            # Reloaded entry with feedback_mode="off" sends 8001005200d3 + 820000000082 and does not subscribe
            entry.options = good_opt["data"]
            self.assertTrue(await smartir.async_setup_entry(hass, entry))
            added_off = []
            await climate_mod.async_setup_entry(hass, entry, added_off.extend)
            mqtt_mod.published.clear()
            mqtt_mod.subs.pop("zigbee2mqtt/0xeasy_run", None)
            await added_off[0].async_added_to_hass()
            self.assertEqual(
                mqtt_mod.published,
                [
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "8001005200d3"}),
                    ("zigbee2mqtt/0xeasy_run/set", {"send_command": "820000000082"}),
                ],
            )
            self.assertNotIn("zigbee2mqtt/0xeasy_run", mqtt_mod.subs)

            # 3. Legacy YAML Easyiot config (/set in controller_data, no feedback_mode) stays compatible
            legacy_data = json.loads(
                importlib.import_module("custom_components.smartir.codes_loader").load_codebook_text("climate", 9999)
            )
            legacy_ent = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "Legacy Easyiot",
                    "device_code": 9999,
                    "model": "0168",
                    "controller_data": "zigbee2mqtt/0xlegacy_easy/set",
                    "delay": 0.0,
                    "mqtt": False,
                },
                legacy_data,
            )
            mqtt_mod.published.clear()
            await legacy_ent.async_added_to_hass()
            self.assertEqual(
                mqtt_mod.published,
                [
                    ("zigbee2mqtt/0xlegacy_easy/set", {"send_command": "8001016800e8"}),
                    ("zigbee2mqtt/0xlegacy_easy/set", {"send_command": "820100000083"}),
                ],
            )
            self.assertIn("zigbee2mqtt/0xlegacy_easy", mqtt_mod.subs)

            # 4. YAML platform setup registers topic & blocks duplicate Config Flow creation
            yaml_added = []
            yaml_cfg = {
                "name": "YAML Easyiot",
                "device_code": 9999,
                "model": "0168",
                "controller_data": "zigbee2mqtt/0xyaml_easy/set",
                "delay": 0.0,
                "mqtt": False,
            }
            await climate_mod.async_setup_platform(hass, yaml_cfg, yaml_added.extend)
            self.assertEqual(len(yaml_added), 1)
            self.assertNotIn("_from_yaml", yaml_cfg)
            yaml_ent = yaml_added[0]
            yaml_ent.entity_id = "climate.yaml_easyiot"
            await yaml_ent.async_added_to_hass()
            self.assertIn("zigbee2mqtt/0xyaml_easy", hass.data[smartir.YAML_CLIMATE_CONTROLLERS_KEY])

            with self.assertRaises(cf.ControllerUsedByYamlError):
                cf.validate_controller(hass, "zigbee2mqtt/0xyaml_easy")
            with self.assertRaises(cf.ControllerUsedByYamlError):
                cf.validate_controller(hass, "zigbee2mqtt/0xyaml_easy/set")

            flow_yaml = cf.SmartIRConfigFlow()
            flow_yaml.hass = hass
            yaml_err_form = await flow_yaml.async_step_climate(
                {"controller_data": "zigbee2mqtt/0xyaml_easy/set", "controller_type": "easyiot", "setup_mode": "match"}
            )
            self.assertEqual(yaml_err_form["step_id"], "climate")
            self.assertEqual(yaml_err_form["errors"]["base"], "controller_used_by_yaml")

            flow_yaml_create = cf.SmartIRConfigFlow()
            flow_yaml_create.hass = hass
            yaml_create_err = await flow_yaml_create._create_climate(
                {
                    "name": "Dup YAML",
                    "controller_type": "easyiot",
                    "model": "0169",
                    "controller_data": "zigbee2mqtt/0xyaml_easy",
                    "feedback_mode": "native",
                    "delay": 0.0,
                }
            )
            self.assertEqual(yaml_create_err["step_id"], "climate_review")
            self.assertEqual(yaml_create_err["errors"]["base"], "controller_used_by_yaml")

            fake_selector = NS(
                SelectSelector=lambda cfg: cfg,
                SelectSelectorConfig=lambda **kw: NS(**kw),
                SelectSelectorMode=NS(DROPDOWN="dropdown"),
            )
            discovered_hubs = {
                "zigbee2mqtt/0xyaml_easy": {"controller_type": "easyiot", "name": "YAML Hub", "model": "ZB-IR01"},
                "zigbee2mqtt/0xfree_easy": {"controller_type": "easyiot", "name": "Free Hub", "model": "ZB-IR01"},
            }
            with patch.object(cf, "ha_selector", fake_selector), patch.object(
                cf, "discover_ir_controllers", return_value=discovered_hubs
            ):
                hub_sch = cf.hub_schema(hass, {})
                ctrl_key = next(k for k in hub_sch.schema if getattr(k, "schema", k) == "controller_data")
                self.assertEqual(ctrl_key.default, "zigbee2mqtt/0xfree_easy")
                labels = {opt["value"]: opt["label"] for opt in hub_sch.schema[ctrl_key].options}
                self.assertIn("[YAML]", labels["zigbee2mqtt/0xyaml_easy"])
                self.assertNotIn("[YAML]", labels["zigbee2mqtt/0xfree_easy"])

            await yaml_ent.async_will_remove_from_hass()
            self.assertNotIn("zigbee2mqtt/0xyaml_easy", hass.data[smartir.YAML_CLIMATE_CONTROLLERS_KEY])
            self.assertEqual(cf.validate_controller(hass, "zigbee2mqtt/0xyaml_easy"), "zigbee2mqtt/0xyaml_easy")

        asyncio.run(scenario())

    def test_z2m_mapping_registry_bridge_enrichment_and_two_step_picker(self):
        from collections import UserDict

        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        cf = importlib.import_module("custom_components.smartir.config_flow")
        easyiot = importlib.import_module("custom_components.smartir.easyiot")

        # 1. HA 2024+ Mapping (UserDict, not dict) + model_id classification matching HC 44
        dev_items = UserDict({
            "dev_zb": NS(
                identifiers={("mqtt", "zigbee2mqtt_0x7cc6b6fffe464721")},
                manufacturer="easyiot",
                model="Infrared remote control equipped with local code library,",
                model_id="ZB-IR01",
                name="0x7cc6b6fffe464721",
                name_by_user=None,
            ),
            "dev_ufo": NS(
                identifiers={("mqtt", "zigbee2mqtt_0xb0e8e8fffe3b0dc6")},
                manufacturer="Tuya",
                model="Universal smart IR remote control (JAVIS G1 learn STOP + RX recovery)",
                model_id="UFO-R4Z",
                name="0xb0e8e8fffe3b0dc6",
                name_by_user=None,
            ),
        })
        ent_items = UserDict({})
        dr_mod = _install_module("homeassistant.helpers.device_registry", async_get=lambda _h: NS(devices=dev_items))
        er_mod = _install_module("homeassistant.helpers.entity_registry", async_get=lambda _h: NS(entities=ent_items))
        sys.modules["homeassistant.helpers"].device_registry = dr_mod
        sys.modules["homeassistant.helpers"].entity_registry = er_mod

        hass = _FakeHass(ROOT)
        reg_disc = easyiot.discover_ir_controllers(hass)
        self.assertEqual(reg_disc["zigbee2mqtt/0x7cc6b6fffe464721"]["controller_type"], "easyiot")
        self.assertEqual(reg_disc["zigbee2mqtt/0xb0e8e8fffe3b0dc6"]["controller_type"], "zs06")
        self.assertEqual(reg_disc["zigbee2mqtt/0x7cc6b6fffe464721"]["ieee_address"], "0x7cc6b6fffe464721")

        # 2. Label formatting cases
        self.assertEqual(
            easyiot.format_controller_label(
                "zigbee2mqtt/0x7cc6b6fffe464721",
                {"description": "bộ IR 01", "friendly_name": "0x7cc6b6fffe464721", "ieee_address": "0x7cc6b6fffe464721"},
            ),
            "bộ IR 01 (0x7cc6b6fffe464721)",
        )
        self.assertEqual(
            easyiot.format_controller_label(
                "zigbee2mqtt/PhongKhach",
                {"description": "Bộ IR UFO", "friendly_name": "PhongKhach", "ieee_address": "0xb0e8e8fffe3b0dc6"},
                in_yaml=True,
                configured=True,
            ),
            "Bộ IR UFO — PhongKhach (0xb0e8e8fffe3b0dc6) [YAML] [Configured]",
        )

        # 3. Retained zigbee2mqtt/bridge/devices enrichment + 2-step Config Flow picker
        bridge_payload = json.dumps([
            {"type": "Coordinator", "ieee_address": "0x00124b00", "friendly_name": "Coordinator"},
            {
                "type": "Router",
                "ieee_address": "0x7cc6b6fffe464721",
                "friendly_name": "0x7cc6b6fffe464721",
                "description": "bộ IR 01",
                "model_id": "ZB-IR01",
                "manufacturer": "easyiot",
                "definition": {"model": "ZB-IR01", "vendor": "easyiot"},
            },
            {
                "type": "Router",
                "ieee_address": "0xb0e8e8fffe3b0dc6",
                "friendly_name": "0xb0e8e8fffe3b0dc6",
                "description": "Bộ IR UFO phòng khách",
                "model_id": "UFO-R4Z",
                "manufacturer": "Tuya",
                "definition": {"model": "UFO-R4Z", "vendor": "Tuya"},
            },
        ])

        orig_sub = mqtt_mod.async_subscribe

        async def _sub_with_bridge(h, topic, cb, qos=0):
            unsub = await orig_sub(h, topic, cb, qos=qos)
            if topic == "zigbee2mqtt/bridge/devices":
                cb(NS(topic=topic, payload=bridge_payload, retain=True))
            return unsub

        fake_selector = NS(
            SelectSelector=lambda cfg: cfg,
            SelectSelectorConfig=lambda **kw: NS(**kw),
            SelectSelectorMode=NS(DROPDOWN="dropdown"),
        )

        async def scenario():
            with patch.object(mqtt_mod, "async_subscribe", side_effect=_sub_with_bridge), patch.object(
                cf, "ha_selector", fake_selector
            ):
                enriched = await easyiot.async_discover_ir_controllers(hass)
                self.assertEqual(enriched["zigbee2mqtt/0x7cc6b6fffe464721"]["description"], "bộ IR 01")
                self.assertEqual(enriched["zigbee2mqtt/0xb0e8e8fffe3b0dc6"]["description"], "Bộ IR UFO phòng khách")

                # Step 1: choose IR type
                flow_easy = cf.SmartIRConfigFlow()
                flow_easy.hass = hass
                step1 = await flow_easy.async_step_climate()
                self.assertEqual(step1["step_id"], "climate")
                self.assertEqual(set(step1["data_schema"].schema), {"controller_type"})

                # Step 2 (easyiot): only ZB-IR01 appears, with description + IEEE ID
                step2_easy = await flow_easy.async_step_climate({"controller_type": "easyiot"})
                self.assertEqual(step2_easy["step_id"], "climate_controller")
                self.assertEqual(step2_easy["description_placeholders"]["found_count"], "1")
                easy_schema = step2_easy["data_schema"].schema
                self.assertEqual({getattr(k, "schema", k) for k in easy_schema}, {"controller_data", "setup_mode"})
                ctrl_key = next(k for k in easy_schema if getattr(k, "schema", k) == "controller_data")
                self.assertEqual(ctrl_key.default, "zigbee2mqtt/0x7cc6b6fffe464721")
                self.assertEqual(
                    easy_schema[ctrl_key].options,
                    [{"value": "zigbee2mqtt/0x7cc6b6fffe464721", "label": "bộ IR 01 (0x7cc6b6fffe464721)"}],
                )

                # Selecting ZB-IR01 advances to climate_capture
                cap = await flow_easy.async_step_climate_controller(
                    {"controller_data": "zigbee2mqtt/0x7cc6b6fffe464721", "setup_mode": "match"}
                )
                self.assertEqual(cap["step_id"], "climate_capture")

                # Step 2 (zs06): only UFO-R4Z appears, with description + IEEE ID
                flow_ufo = cf.SmartIRConfigFlow()
                flow_ufo.hass = hass
                step2_ufo = await flow_ufo.async_step_climate({"controller_type": "zs06"})
                self.assertEqual(step2_ufo["step_id"], "climate_controller")
                self.assertEqual(step2_ufo["description_placeholders"]["found_count"], "1")
                ufo_schema = step2_ufo["data_schema"].schema
                ufo_key = next(k for k in ufo_schema if getattr(k, "schema", k) == "controller_data")
                self.assertEqual(
                    ufo_schema[ufo_key].options,
                    [{"value": "zigbee2mqtt/0xb0e8e8fffe3b0dc6", "label": "Bộ IR UFO phòng khách (0xb0e8e8fffe3b0dc6)"}],
                )

        asyncio.run(scenario())

    def test_z2m_builtin_javis_ir_g1_unique_id_suffix_and_capture_warning(self):
        from collections import UserDict

        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        cf = importlib.import_module("custom_components.smartir.config_flow")
        easyiot = importlib.import_module("custom_components.smartir.easyiot")
        ir_discovery = importlib.import_module("custom_components.smartir.ir_discovery")

        # 0. Canonical home is ir_discovery; easyiot retains backward-compatible re-exports
        self.assertEqual(ir_discovery.discover_ir_controllers.__module__, "custom_components.smartir.ir_discovery")
        self.assertIs(easyiot.discover_ir_controllers, ir_discovery.discover_ir_controllers)
        self.assertIs(easyiot.async_discover_ir_controllers, ir_discovery.async_discover_ir_controllers)
        self.assertIs(easyiot._classify_model, ir_discovery._classify_model)
        self.assertIs(easyiot.format_controller_label, ir_discovery.format_controller_label)
        self.assertIs(easyiot.detect_controller_type, ir_discovery.detect_controller_type)

        # 1. Both built-in JAVIS-IR-G1 and external UFO-R4Z classify as zs06
        self.assertEqual(
            ir_discovery._classify_model(
                "Universal smart IR remote control (JAVIS G1 learn STOP + RX recovery)",
                "JAVIS",
                "JAVIS-IR-G1",
            ),
            "zs06",
        )
        self.assertEqual(
            ir_discovery._classify_model(
                "Universal smart IR remote control (JAVIS G1 learn STOP + RX recovery)",
                "Tuya",
                "UFO-R4Z",
            ),
            "zs06",
        )

        # 2. Registry discovery without bridge/devices: JAVIS-IR-G1 model_id + Z2M _zigbee2mqtt unique_id suffixes
        dev_items = UserDict({
            "dev_javis": NS(
                identifiers={("mqtt", "zigbee2mqtt_0x1111111111111111")},
                manufacturer="JAVIS",
                model="Universal smart IR remote control (JAVIS G1 learn STOP + RX recovery)",
                model_id="JAVIS-IR-G1",
                name="0x1111111111111111",
                name_by_user=None,
            ),
            "dev_ufo_uid": NS(
                identifiers={("mqtt", "zigbee2mqtt_0xb0e8e8fffe3b0dc6")},
                manufacturer="Unknown",
                model="Generic IR",
                model_id="GENERIC",
                name="0xb0e8e8fffe3b0dc6",
                name_by_user=None,
            ),
            "dev_easy_uid": NS(
                identifiers={("mqtt", "zigbee2mqtt_0x7cc6b6fffe464721")},
                manufacturer="Unknown",
                model="Generic IR",
                model_id="GENERIC",
                name="0x7cc6b6fffe464721",
                name_by_user=None,
            ),
        })
        ent_items = UserDict({
            "e1": NS(device_id="dev_ufo_uid", unique_id="0xb0e8e8fffe3b0dc6_learned_ir_code_zigbee2mqtt"),
            "e2": NS(device_id="dev_ufo_uid", unique_id="0xb0e8e8fffe3b0dc6_switch_learn_ir_code_zigbee2mqtt"),
            "e3": NS(device_id="dev_easy_uid", unique_id="0x7cc6b6fffe464721_last_received_command_zigbee2mqtt"),
        })
        dr_mod = _install_module("homeassistant.helpers.device_registry", async_get=lambda _h: NS(devices=dev_items))
        er_mod = _install_module("homeassistant.helpers.entity_registry", async_get=lambda _h: NS(entities=ent_items))
        sys.modules["homeassistant.helpers"].device_registry = dr_mod
        sys.modules["homeassistant.helpers"].entity_registry = er_mod

        hass = _FakeHass(ROOT)
        reg_disc = ir_discovery.discover_ir_controllers(hass)
        self.assertEqual(reg_disc["zigbee2mqtt/0x1111111111111111"]["controller_type"], "zs06")
        self.assertEqual(reg_disc["zigbee2mqtt/0xb0e8e8fffe3b0dc6"]["controller_type"], "zs06")
        self.assertEqual(reg_disc["zigbee2mqtt/0x7cc6b6fffe464721"]["controller_type"], "easyiot")
        self.assertEqual(ir_discovery.detect_controller_type(hass, "zigbee2mqtt/0x1111111111111111"), "zs06")

        # 3. detect_controller_type state fallbacks for Z2M button/infrared entities
        empty_dr = _install_module("homeassistant.helpers.device_registry", async_get=lambda _h: NS(devices=UserDict({})))
        empty_er = _install_module("homeassistant.helpers.entity_registry", async_get=lambda _h: NS(entities=UserDict({})))
        with patch.object(sys.modules["homeassistant.helpers"], "device_registry", empty_dr), patch.object(
            sys.modules["homeassistant.helpers"], "entity_registry", empty_er
        ):
            hass.states = NS(get=lambda eid: NS(state="unknown") if eid == "button.0x2222_switch_learn_ir_code" else None)
            self.assertEqual(ir_discovery.detect_controller_type(hass, "zigbee2mqtt/0x2222"), "zs06")
            hass.states = NS(get=lambda eid: NS(state="unknown") if eid == "infrared.0x3333_learned_ir_timings" else None)
            self.assertEqual(ir_discovery.detect_controller_type(hass, "zigbee2mqtt/0x3333"), "zs06")

        # 4. async_discover_ir_controllers enriches built-in JAVIS-IR-G1, external UFO-R4Z, and ZB-IR01 together
        bridge_payload = json.dumps([
            {
                "type": "Router",
                "ieee_address": "0x1111111111111111",
                "friendly_name": "0x1111111111111111",
                "description": "Bộ IR G1 tích hợp",
                "model_id": "TS1201",
                "manufacturer": "_TZ3290_gnl5a6a5xvql7c2a",
                "definition": {"model": "JAVIS-IR-G1", "vendor": "JAVIS"},
            },
            {
                "type": "Router",
                "ieee_address": "0xb0e8e8fffe3b0dc6",
                "friendly_name": "0xb0e8e8fffe3b0dc6",
                "description": "Bộ IR UFO phòng khách",
                "model_id": "TS1201",
                "manufacturer": "_TZ3290_gnl5a6a5xvql7c2a",
                "definition": {"model": "UFO-R4Z", "vendor": "Tuya"},
            },
            {
                "type": "Router",
                "ieee_address": "0x7cc6b6fffe464721",
                "friendly_name": "0x7cc6b6fffe464721",
                "description": "bộ IR 01",
                "model_id": "ZB-IR01",
                "manufacturer": "easyiot",
                "definition": {"model": "ZB-IR01", "vendor": "easyiot"},
            },
        ])
        orig_sub = mqtt_mod.async_subscribe

        async def _sub_with_bridge(h, topic, cb, qos=0):
            unsub = await orig_sub(h, topic, cb, qos=qos)
            if topic == "zigbee2mqtt/bridge/devices":
                cb(NS(topic=topic, payload=bridge_payload, retain=True))
            return unsub

        fake_selector = NS(
            SelectSelector=lambda cfg: cfg,
            SelectSelectorConfig=lambda **kw: NS(**kw),
            SelectSelectorMode=NS(DROPDOWN="dropdown"),
        )

        async def scenario():
            with patch.object(mqtt_mod, "async_subscribe", side_effect=_sub_with_bridge), patch.object(
                cf, "ha_selector", fake_selector
            ):
                enriched = await ir_discovery.async_discover_ir_controllers(hass)
                info = enriched["zigbee2mqtt/0x1111111111111111"]
                self.assertEqual(info["controller_type"], "zs06")
                self.assertEqual(info["description"], "Bộ IR G1 tích hợp")
                self.assertEqual(info["model"], "JAVIS-IR-G1")

                # 2-step Config Flow: zs06 dropdown includes BOTH JAVIS-IR-G1 and UFO-R4Z
                flow_zs06 = cf.SmartIRConfigFlow()
                flow_zs06.hass = hass
                step2_zs06 = await flow_zs06.async_step_climate({"controller_type": "zs06"})
                self.assertEqual(step2_zs06["step_id"], "climate_controller")
                self.assertEqual(step2_zs06["description_placeholders"]["found_count"], "2")
                zs06_schema = step2_zs06["data_schema"].schema
                zs06_key = next(k for k in zs06_schema if getattr(k, "schema", k) == "controller_data")
                self.assertEqual(
                    zs06_schema[zs06_key].options,
                    [
                        {"value": "zigbee2mqtt/0x1111111111111111", "label": "Bộ IR G1 tích hợp (0x1111111111111111)"},
                        {"value": "zigbee2mqtt/0xb0e8e8fffe3b0dc6", "label": "Bộ IR UFO phòng khách (0xb0e8e8fffe3b0dc6)"},
                    ],
                )

                # 2-step Config Flow: easyiot dropdown ONLY lists ZB-IR01
                flow_easy = cf.SmartIRConfigFlow()
                flow_easy.hass = hass
                step2_easy = await flow_easy.async_step_climate({"controller_type": "easyiot"})
                self.assertEqual(step2_easy["step_id"], "climate_controller")
                self.assertEqual(step2_easy["description_placeholders"]["found_count"], "1")
                easy_schema = step2_easy["data_schema"].schema
                easy_key = next(k for k in easy_schema if getattr(k, "schema", k) == "controller_data")
                self.assertEqual(
                    easy_schema[easy_key].options,
                    [{"value": "zigbee2mqtt/0x7cc6b6fffe464721", "label": "bộ IR 01 (0x7cc6b6fffe464721)"}],
                )

            # 5. Config Flow logs WARNING with TimeoutError when capture times out
            hass.async_create_task = asyncio.create_task
            flow = cf.SmartIRConfigFlow()
            flow.hass = hass
            flow.flow_id = "flow_timeout_warn_test"
            flow.async_show_progress = lambda **kw: {"type": "show_progress", **kw}
            flow.async_show_progress_done = lambda **kw: {"type": "show_progress_done", **kw}
            flow._controller_type = "zs06"
            flow._manufacturer = "Panasonic"
            flow._pending_capture = {"controller_data": "zigbee2mqtt/0x1111111111111111"}

            with patch.object(cf, "capture_profile", side_effect=TimeoutError()), self.assertLogs(
                "custom_components.smartir.config_flow", level="WARNING"
            ) as cm:
                prog = await flow.async_step_climate_capture_wait()
                await prog["progress_task"]
                done = await flow.async_step_climate_capture_wait()

            self.assertEqual(done, {"type": "show_progress_done", "next_step_id": "climate_capture"})
            self.assertTrue(any("TimeoutError" in line for line in cm.output), cm.output)

        asyncio.run(scenario())

    def test_ha_2024_4_4_compatibility_climate_fan_and_config_flow(self):
        from collections import UserDict

        _install_stubs(
            options_flow_has_config_entry=False,
            ha_version="2024.4.4",
            has_event_state_changed_data=False,
            fan_has_turn_on_off=False,
        )
        self.assertFalse(hasattr(sys.modules["homeassistant.core"], "EventStateChangedData"))
        fan_const = sys.modules["homeassistant.components.fan"].FanEntityFeature
        self.assertFalse(hasattr(fan_const, "TURN_ON"))
        self.assertFalse(hasattr(fan_const, "TURN_OFF"))

        smartir = importlib.import_module("custom_components.smartir")
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        fan_mod = importlib.import_module("custom_components.smartir.fan")
        importlib.import_module("custom_components.smartir.light")
        importlib.import_module("custom_components.smartir.media_player")
        cf = importlib.import_module("custom_components.smartir.config_flow")
        easyiot = importlib.import_module("custom_components.smartir.easyiot")
        importlib.import_module("custom_components.smartir.zs06")

        # HA 2024.4.4 DeviceEntry objects have no `model_id` attribute.
        dev_items = UserDict({
            "dev_zb": NS(
                identifiers={("mqtt", "zigbee2mqtt_0x7cc6b6fffe464721")},
                manufacturer="easyiot",
                model="Infrared remote control equipped with local code library,",
                name="0x7cc6b6fffe464721",
                name_by_user=None,
            ),
            "dev_ufo": NS(
                identifiers={("mqtt", "zigbee2mqtt_0xb0e8e8fffe3b0dc6")},
                manufacturer="Tuya",
                model="Universal smart IR remote control UFO-R4Z",
                name="0xb0e8e8fffe3b0dc6",
                name_by_user=None,
            ),
        })
        ent_items = UserDict({})
        dr_mod = _install_module("homeassistant.helpers.device_registry", async_get=lambda _h: NS(devices=dev_items))
        er_mod = _install_module("homeassistant.helpers.entity_registry", async_get=lambda _h: NS(entities=ent_items))
        sys.modules["homeassistant.helpers"].device_registry = dr_mod
        sys.modules["homeassistant.helpers"].entity_registry = er_mod

        fake_selector = NS(
            SelectSelector=lambda cfg: cfg,
            SelectSelectorConfig=lambda **kw: NS(**kw),
            SelectSelectorMode=NS(DROPDOWN="dropdown"),
        )

        async def scenario():
            easy_entry = NS(
                entry_id="entry_easy_2024_4",
                unique_id="zigbee2mqtt/0x7cc6b6fffe464721",
                data={
                    "kind": "climate",
                    "name": "AC IR01",
                    "controller_type": "easyiot",
                    "device_code": 9999,
                    "model": "054a",
                    "manufacturer": "Panasonic",
                    "controller_data": "zigbee2mqtt/0x7cc6b6fffe464721",
                    "feedback_mode": "native",
                    "delay": 0.5,
                },
                options={},
            )
            ufo_entry = NS(
                entry_id="entry_ufo_2024_4",
                unique_id="zigbee2mqtt/0xb0e8e8fffe3b0dc6",
                data={
                    "kind": "climate",
                    "name": "AC UFO",
                    "device_code": 1000,
                    "controller_data": "zigbee2mqtt/0xb0e8e8fffe3b0dc6",
                    "feedback_mode": "protocol",
                },
                options={},
            )
            hass = _FakeHass(ROOT, entries=[easy_entry, ufo_entry])

            # 1. FanEntity works without FanEntityFeature.TURN_ON / TURN_OFF and without EventStateChangedData
            fan_data = await smartir.Helper.load_device_json(hass, "fan", 1000)
            fan_entity = fan_mod.SmartIRFan(
                hass,
                {"name": "Fan 2024.4", "device_code": 1000, "controller_data": "zigbee2mqtt/fan", "delay": 0.5, "mqtt": True},
                fan_data,
            )
            self.assertTrue(fan_entity.supported_features & fan_const.SET_SPEED)
            sent = []
            fan_entity._controller = NS(send=lambda cmd: _collect(sent, cmd))
            await fan_entity.async_turn_on()
            self.assertEqual(len(sent), 1)
            fan_entity._async_power_sensor_changed(
                NS(data={"entity_id": "binary_sensor.p", "old_state": NS(state="off"), "new_state": NS(state="on")})
            )
            self.assertEqual(fan_entity.state, "on")

            # 2. ClimateEntity works without EventStateChangedData
            cli_data = await smartir.Helper.load_device_json(hass, "climate", 9999)
            cli_entity = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "AC 2024.4",
                    "device_code": 9999,
                    "model": "054a",
                    "controller_data": "zigbee2mqtt/0x7cc6b6fffe464721",
                    "delay": 0.5,
                    "mqtt": False,
                },
                cli_data,
            )
            cli_entity._async_temp_sensor_changed(NS(data={"new_state": NS(state="25.5")}))
            self.assertEqual(cli_entity.current_temperature, 25.5)

            # 3. Registry discovery without `model_id` works for ZB-IR01 & UFO-R4Z
            disc = easyiot.discover_ir_controllers(hass)
            self.assertEqual(disc["zigbee2mqtt/0x7cc6b6fffe464721"]["controller_type"], "easyiot")
            self.assertEqual(disc["zigbee2mqtt/0xb0e8e8fffe3b0dc6"]["controller_type"], "zs06")

            # 4. Config Flow (2-step picker) & Options Flow (self.handler fallback)
            with patch.object(cf, "ha_selector", fake_selector):
                flow = cf.SmartIRConfigFlow()
                flow.hass = hass
                menu = await flow.async_step_user()
                self.assertEqual(menu["type"], "menu")
                step1 = await flow.async_step_climate()
                self.assertEqual(step1["step_id"], "climate")
                step2 = await flow.async_step_climate({"controller_type": "easyiot"})
                self.assertEqual(step2["step_id"], "climate_controller")
                cap = await flow.async_step_climate_controller(
                    {"controller_data": "zigbee2mqtt/0x7cc6b6fffe464722", "setup_mode": "match"}
                )
                self.assertEqual(cap["step_id"], "climate_capture")

                opt_easy = cf.SmartIRConfigFlow.async_get_options_flow(easy_entry)
                opt_easy.hass = hass
                opt_easy.handler = easy_entry.entry_id
                form_easy = await opt_easy.async_step_init()
                self.assertEqual(form_easy["type"], "form")
                saved_easy = await opt_easy.async_step_init(
                    {
                        "name": "AC IR01",
                        "model": "054a",
                        "controller_data": "zigbee2mqtt/0x7cc6b6fffe464721",
                        "feedback_mode": "off",
                        "delay": 0.5,
                    }
                )
                self.assertEqual(saved_easy["type"], "create_entry")
                self.assertEqual(saved_easy["data"]["feedback_mode"], "off")

                opt_ufo = cf.SmartIRConfigFlow.async_get_options_flow(ufo_entry)
                opt_ufo.hass = hass
                opt_ufo.handler = ufo_entry.entry_id
                form_ufo = await opt_ufo.async_step_init()
                self.assertEqual(form_ufo["type"], "form")
                saved_ufo = await opt_ufo.async_step_init(
                    {
                        "name": "AC UFO",
                        "device_code": 1000,
                        "controller_data": "zigbee2mqtt/0xb0e8e8fffe3b0dc6",
                        "feedback_mode": "observe",
                    }
                )
                self.assertEqual(saved_ufo["type"], "create_entry")
                self.assertEqual(saved_ufo["data"]["feedback_mode"], "observe")

        asyncio.run(scenario())

    def test_legacy_rx_profile_turn_off_preserves_swing_and_sends_off_ir(self):
        _install_stubs()
        mqtt_mod = sys.modules["homeassistant.components.mqtt"]
        climate_mod = importlib.import_module("custom_components.smartir.climate")
        ir_profile = importlib.import_module("custom_components.smartir.ir_profile")

        prof_1183 = ir_profile.compile_legacy_profile(str(ROOT), 1183)
        prof_1000 = ir_profile.compile_legacy_profile(str(ROOT), 1000)

        off_b64 = prof_1183["data"]["commands"]["off"]
        self.assertTrue(ir_profile.broadlink_tx(off_b64))
        self.assertTrue(ir_profile.broadlink_tx(off_b64.rstrip("=")))
        with self.assertRaises(ValueError):
            ir_profile.broadlink_tx("not!base64")
        with self.assertRaises(ValueError):
            ir_profile.broadlink_tx("abcde")

        async def scenario():
            # 1. Legacy profile with swingModes (code 1183, Gree) where commands["off"] is a str
            hass = _FakeHass(ROOT)
            topic = "zigbee2mqtt/0xb0e8e8fffeecb1b6"
            ent = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "Gree1183",
                    "device_code": 1183,
                    "controller_data": topic,
                    "delay": 0,
                    "mqtt": False,
                    "unique_id": "gree1183",
                    "rx_profile": prof_1183,
                    "feedback_mode": "protocol",
                    "tx_guard": 0.0,
                    "stop_wait": 0.0,
                    "rearm_delay": 0.0,
                },
                prof_1183["data"],
            )
            self.assertEqual(ent._swing_modes_for("off", "auto"), [])
            self.assertEqual(ent._fans_for("off"), [])
            self.assertEqual(ent._swing_modes_for(None, "auto"), [])

            await ent.async_added_to_hass()

            # Setting fan mode while OFF before ever turning on must not crash on None _last_on_operation
            await ent.async_set_fan_mode("low")
            self.assertEqual(ent.fan_mode, "low")
            self.assertIn(ent.swing_mode, ent.swing_modes)

            # Turn on, set swing="mid", fan="auto", temperature=26.0
            await ent.async_set_hvac_mode("cool")
            await ent.async_set_swing_mode("mid")
            await ent.async_set_fan_mode("auto")
            await ent.async_set_temperature(temperature=26.0)
            self.assertEqual(
                (ent.hvac_mode, ent.target_temperature, ent.fan_mode, ent.swing_mode),
                ("cool", 26.0, "auto", "mid"),
            )

            # Turning off via async_set_hvac_mode("off") must send IR and preserve swing_mode
            mqtt_mod.published.clear()
            await ent.async_set_hvac_mode("off")
            self.assertTrue(
                any(
                    t == f"{topic}/set" and isinstance(p, dict) and "ir_code_to_send" in p
                    for t, p in mqtt_mod.published
                )
            )
            self.assertEqual(ent.hvac_mode, "off")
            self.assertEqual(ent.swing_mode, "mid")
            self.assertEqual(ent.target_temperature, 26.0)
            self.assertEqual(ent.fan_mode, "auto")

            # Turn back on and turn off via async_turn_off()
            await ent.async_turn_on()
            self.assertEqual(ent.hvac_mode, "cool")
            self.assertEqual(ent.swing_mode, "mid")

            mqtt_mod.published.clear()
            await ent.async_turn_off()
            self.assertTrue(
                any(
                    t == f"{topic}/set" and isinstance(p, dict) and "ir_code_to_send" in p
                    for t, p in mqtt_mod.published
                )
            )
            self.assertEqual(ent.hvac_mode, "off")
            self.assertEqual(ent.swing_mode, "mid")
            await ent.async_will_remove_from_hass()

            # 2. Legacy profile without swingModes (code 1000)
            topic_1000 = "zigbee2mqtt/0x1000off"
            ent_1000 = climate_mod.SmartIRClimate(
                hass,
                {
                    "name": "NoSwing1000",
                    "device_code": 1000,
                    "controller_data": topic_1000,
                    "delay": 0,
                    "mqtt": False,
                    "unique_id": "noswing1000",
                    "rx_profile": prof_1000,
                    "feedback_mode": "protocol",
                    "tx_guard": 0.0,
                    "stop_wait": 0.0,
                    "rearm_delay": 0.0,
                },
                prof_1000["data"],
            )
            await ent_1000.async_added_to_hass()
            await ent_1000.async_set_hvac_mode("cool")
            mqtt_mod.published.clear()
            await ent_1000.async_set_hvac_mode("off")
            self.assertTrue(
                any(
                    t == f"{topic_1000}/set" and isinstance(p, dict) and "ir_code_to_send" in p
                    for t, p in mqtt_mod.published
                )
            )
            self.assertEqual(ent_1000.hvac_mode, "off")
            await ent_1000.async_will_remove_from_hass()

        asyncio.run(scenario())

    def test_duplicate_controller_shows_dedicated_error(self):
        _install_stubs()
        cf = importlib.import_module("custom_components.smartir.config_flow")
        fake_selector = NS(
            SelectSelector=lambda cfg: cfg,
            SelectSelectorConfig=lambda **kw: NS(**kw),
            SelectSelectorMode=NS(DROPDOWN="dropdown"),
        )

        # Verify translations exist in strings, en, vi under both config.error and options.error
        for rel in ("strings.json", "translations/en.json", "translations/vi.json"):
            data = json.loads((ROOT / "custom_components" / "smartir" / rel).read_text(encoding="utf-8"))
            self.assertIn("controller_already_configured", data["config"]["error"], rel)
            self.assertIn("controller_already_configured", data["options"]["error"], rel)

        existing_entry = NS(
            entry_id="01MA1PNG4GGWV14HM5V3NY5G9Z",
            unique_id="zigbee2mqtt/0xb0e8e8fffeecb1b6",
            title="SmartIR UFO-R4Z - FUJITSU HL",
            data={
                "kind": "climate",
                "name": "SmartIR UFO-R4Z - FUJITSU HL",
                "device_code": 90002,
                "controller_data": "zigbee2mqtt/0xb0e8e8fffeecb1b6",
                "feedback_mode": "protocol",
            },
            options={},
        )
        hass = _FakeHass(ROOT, entries=[existing_entry])

        with self.assertRaises(cf.ControllerAlreadyConfiguredError):
            cf.validate_controller(hass, "zigbee2mqtt/0xb0e8e8fffeecb1b6")
        with self.assertRaises(cf.ControllerAlreadyConfiguredError):
            cf.validate_controller(hass, "zigbee2mqtt/0xb0e8e8fffeecb1b6/set")
        self.assertEqual(
            cf.validate_controller(
                hass, "zigbee2mqtt/0xb0e8e8fffeecb1b6", exclude=existing_entry.entry_id
            ),
            "zigbee2mqtt/0xb0e8e8fffeecb1b6",
        )

        async def scenario():
            with patch.object(cf, "ha_selector", fake_selector):
                # 1. 2-step controller picker (Select UFO-R4Z / ZS06 device)
                flow_picker = cf.SmartIRConfigFlow()
                flow_picker.hass = hass
                await flow_picker.async_step_climate({"controller_type": "zs06"})
                err_picker = await flow_picker.async_step_climate_controller(
                    {"controller_data": "zigbee2mqtt/0xb0e8e8fffeecb1b6", "setup_mode": "manual"}
                )
                self.assertEqual(err_picker["step_id"], "climate_controller")
                self.assertEqual(err_picker["errors"]["base"], "controller_already_configured")

                # 2. Direct topic submit in async_step_climate
                flow_direct = cf.SmartIRConfigFlow()
                flow_direct.hass = hass
                err_direct = await flow_direct.async_step_climate(
                    {
                        "controller_data": "zigbee2mqtt/0xb0e8e8fffeecb1b6",
                        "controller_type": "zs06",
                        "setup_mode": "manual",
                    }
                )
                self.assertEqual(err_direct["step_id"], "climate")
                self.assertEqual(err_direct["errors"]["base"], "controller_already_configured")

                # 3. Direct create climate entry
                flow_create = cf.SmartIRConfigFlow()
                flow_create.hass = hass
                err_create = await flow_create._create_climate(
                    {
                        "name": "Gree Test",
                        "device_code": 1183,
                        "controller_data": "zigbee2mqtt/0xb0e8e8fffeecb1b6",
                        "feedback_mode": "protocol",
                    }
                )
                self.assertEqual(err_create["step_id"], "climate_review")
                self.assertEqual(err_create["errors"]["base"], "controller_already_configured")

        asyncio.run(scenario())


class _FakeRespUpdate:
    def __init__(self, payload):
        self.status = 200
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload


async def _collect(target, item):
    target.append(item)


if __name__ == "__main__":
    unittest.main(verbosity=2)
