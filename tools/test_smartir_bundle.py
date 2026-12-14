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


def _install_stubs(*, options_flow_has_config_entry: bool = True, ha_version: str = "2026.11.0"):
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
    _install_module("homeassistant.core", callback=lambda fn: fn, HomeAssistant=object, Event=Event, EventStateChangedData=dict)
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
    hvac_modes = StrEnum("HVACMode", {"OFF": "off", "COOL": "cool", "HEAT": "heat", "AUTO": "auto", "DRY": "dry", "FAN_ONLY": "fan_only"})
    _install_module("homeassistant.components.climate", ClimateEntity=type("ClimateEntity", (Entity,), {}), PLATFORM_SCHEMA=_Schema({}))
    _install_module(
        "homeassistant.components.climate.const",
        ClimateEntityFeature=c_feats,
        HVACMode=hvac_modes,
        HVAC_MODES=[m.value for m in hvac_modes],
        ATTR_HVAC_MODE="hvac_mode",
    )

    f_feats = IntFlag("FanEntityFeature", {"SET_SPEED": 1, "TURN_OFF": 2, "TURN_ON": 4, "DIRECTION": 8, "OSCILLATE": 16})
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
        self.assertEqual(hacs["homeassistant"], "2024.10.0")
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
