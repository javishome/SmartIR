"""Bounded v2 profile loader. RX references never fall back to TX templates."""
import base64
import binascii
import json
import math
import os
from pathlib import Path
from datetime import datetime, timezone

from .ir_matcher import compile_references, match, state_key
from .broadlink2tuya import encode_ir, get_raw_from_broadlink

CONTROLLER = "Zigbee2MQTT-ZS06"
MAX_BYTES = 2_000_000
MAX_PULSES = 4096  # Software bound, not a measured hardware limit.
MAX_REFERENCES = 256
MAX_CODEBOOK_REFERENCES = 4096
HA_MODES = {"cool", "heat", "auto", "heat_cool", "dry", "fan_only"}


def bundled_catalog():
    """Small UI catalog; only TX formats the ZS06 can send today."""
    catalog = []
    for path in sorted((Path(__file__).parent / "codes" / "climate").glob("*.json"), key=lambda item: int(item.stem)):
        try:
            source = json.loads(path.read_bytes())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if (source.get("supportedController"), source.get("commandsEncoding")) != ("Broadlink", "Base64"):
            continue
        manufacturer = source.get("manufacturer")
        if isinstance(manufacturer, str) and manufacturer:
            catalog.append({"device_code": int(path.stem), "manufacturer": manufacturer,
                            "models": tuple(source.get("supportedModels", ()))})
    return catalog


def _codebook_leaves(commands):
    if not isinstance(commands, dict):
        raise ValueError("commands: expected object")
    if "off" in commands:
        yield "off", {"power": "off", "mode": None, "fan": None,
                      "temperature": None}, commands["off"]
    for mode, fans in commands.items():
        if mode in ("off", "on"):
            continue
        if not isinstance(fans, dict):
            yield mode, None, fans
            continue
        for fan, grid in fans.items():
            if not isinstance(grid, dict):
                yield f"{mode}/{fan}", None, grid
                continue
            for key, value in grid.items():
                if isinstance(value, dict):
                    for temperature, command in value.items():
                        try:
                            state = {"power": "on", "mode": mode, "fan": fan, "swing": key,
                                     "temperature": None if mode == "fan_only" else float(temperature)}
                        except (TypeError, ValueError):
                            state = None
                        yield f"{mode}/{fan}/{key}/{temperature}", state, command
                else:
                    try:
                        state = {"power": "on", "mode": mode, "fan": fan,
                                 "temperature": None if mode == "fan_only" else float(key)}
                    except (TypeError, ValueError):
                        state = None
                    yield f"{mode}/{fan}/{key}", state, value


def normalize_broadlink_raw(raw_all):
    """Strip trailing >=65535 sentinels, trim trailing even space, clamp interior gaps."""
    trimmed = list(raw_all)
    while trimmed and trimmed[-1] >= 65535:
        trimmed.pop()
    if len(trimmed) % 2 == 0 and len(trimmed) > 1:
        trimmed.pop()
    if not trimmed or any(t <= 0 for t in trimmed):
        raise ValueError("invalid timings")
    return [min(t, 65535) for t in trimmed]


def compile_broadlink_codebook(code):
    """Compile one bundled Broadlink codebook; decoded TX is candidate-only."""
    if type(code) != int or code <= 0:
        raise ValueError("experimentalRxCodebook: expected positive integer")
    path = Path(__file__).parent / "codes" / "climate" / f"{code}.json"
    try:
        source = json.loads(path.read_text())
    except FileNotFoundError as err:
        raise ValueError(f"experimentalRxCodebook: code {code} not found") from err
    if source.get("supportedController") != "Broadlink" or source.get("commandsEncoding") != "Base64":
        raise ValueError("experimentalRxCodebook: expected Broadlink Base64 library")
    references, invalid = [], []
    for name, state, command in _codebook_leaves(source.get("commands")):
        try:
            if state is None or not isinstance(command, str):
                raise ValueError("unsupported command shape")
            packet = base64.b64decode(command, validate=True)
            if len(packet) < 8 or packet[:2] != b"\x26\x00":
                raise ValueError("invalid packet header")
            length = int.from_bytes(packet[2:4], "little")
            if not 3 <= length <= 8192 or len(packet) < 4 + length:
                raise ValueError("invalid packet length")
            raw = normalize_broadlink_raw(get_raw_from_broadlink(packet.hex()))
            if not 3 <= len(raw) <= MAX_PULSES:
                raise ValueError("invalid timings length")
        except (ValueError, TypeError, binascii.Error, IndexError, OverflowError):
            invalid.append(name)
            continue
        references.append({"number": name, "state": state, "timings_us": raw,
                           "source": "candidate", "applyable": state["mode"] in HA_MODES})
    if not references:
        raise ValueError("experimentalRxCodebook: invalid number of references")
    groups = {}
    for reference in references:
        groups.setdefault(tuple(reference["timings_us"]), []).append(reference)
    candidates, conflicts = [], []
    for group in groups.values():
        states = [reference["state"] for reference in group]
        state = {field: states[0].get(field) if len({sample.get(field) for sample in states}) == 1 else None
                 for field in ("power", "mode", "fan", "swing", "temperature")}
        preserve = [field for field in ("fan", "swing", "temperature") if state[field] is None]
        applyable = (all(reference["applyable"] for reference in group)
                     and state["power"] is not None and state["mode"] is not None)
        candidates.append({**group[0], "state": state, "applyable": applyable,
                           "preserve_fields": preserve})
        if len(group) > 1 and any(sample != states[0] for sample in states[1:]):
            conflicts.append({"references": [reference["number"] for reference in group],
                              "applyable": applyable, "preserve_fields": preserve})
    if len(candidates) > MAX_CODEBOOK_REFERENCES:
        raise ValueError("experimentalRxCodebook: too many unique references")
    return {"source": source,
            "metadata": {"device_code": code, "manufacturer": source.get("manufacturer"),
                         "supported_models": source.get("supportedModels"),
                         "controller": "Broadlink", "encoding": "Base64"},
            "references": references, "candidate_references": candidates,
            "invalid": invalid, "conflicts": conflicts}


def legacy_codebook_probe(code):
    """Backward-compatible diagnostic references for the selected bundled codebook."""
    compiled = compile_broadlink_codebook(code)
    return compiled["references"], compiled["invalid"]


def _overlay_references(config_dir, code, source):
    """Read user-verified RX only; bundled commands remain the candidate source."""
    path = Path(config_dir) / "javis_ir" / "feedback" / "climate" / f"{code}.json"
    if not path.exists():
        return []
    content = path.read_bytes()
    if len(content) > MAX_BYTES:
        raise ValueError("feedback overlay exceeds 2 MB")
    try:
        overlay = json.loads(content)
    except json.JSONDecodeError as err:
        raise ValueError("feedback overlay: invalid JSON") from err
    if (not isinstance(overlay, dict) or overlay.get("formatVersion") != 1
            or overlay.get("deviceCode") != code or not isinstance(overlay.get("samples"), list)):
        raise ValueError("feedback overlay: expected v1 samples for this device")
    modes = set(source.get("operationModes", ())) & HA_MODES
    fans, swings = set(source.get("fanModes", ())), set(source.get("swingModes", ()))
    low, high, step = source.get("minTemperature"), source.get("maxTemperature"), source.get("precision")
    references = []
    for index, sample in enumerate(overlay["samples"], 1):
        if not isinstance(sample, dict) or not isinstance(sample.get("state"), dict):
            raise ValueError("feedback overlay: sample state required")
        state = sample["state"]
        if set(state) - {"power", "mode", "fan", "swing", "temperature"} or state.get("power") not in ("on", "off"):
            raise ValueError("feedback overlay: invalid state")
        if state["power"] == "on" and state.get("mode") not in modes:
            raise ValueError("feedback overlay: unsupported HVAC mode")
        if state.get("fan") is not None and state["fan"] not in fans:
            raise ValueError("feedback overlay: unsupported fan")
        if state.get("swing") is not None and state["swing"] not in swings:
            raise ValueError("feedback overlay: unsupported swing")
        temp = state.get("temperature")
        if temp is not None and (not number(temp, low, high) or (temp - low) / step % 1):
            raise ValueError("feedback overlay: invalid temperature")
        raw = signed_timings(signal(sample.get("signal"))["timings"])
        preserve = [field for field in ("fan", "swing", "temperature") if state.get(field) is None]
        references.append({"number": index, "state": dict(state), "timings_us": raw,
                           "source": "verified", "applyable": True,
                           "preserve_fields": preserve})
        if len(references) > MAX_REFERENCES:
            raise ValueError("feedback overlay: too many references")
    return references


def compile_legacy_profile(config_dir, code):
    """Make the selected bundled Broadlink codebook the sole TX/candidate model."""
    compiled = compile_broadlink_codebook(code)
    source = compiled["source"]
    references = _overlay_references(config_dir, code, source)
    return {"data": source, "references": references,
            "candidate_references": compiled["candidate_references"],
            "candidate_invalid": compiled["invalid"], "candidate_conflicts": compiled["conflicts"],
            "match_index": compile_references(references),
            "candidate_match_index": compile_references(compiled["candidate_references"]),
            "matcher": {"absolute_us": 100, "relative": .15, "margin": .25},
            "tx_encoding": "BroadlinkBase64", "tx_enabled": True, "legacy": True}


def profile_test_reference(profile, action):
    """Return one explicit bundled TX command for the config-flow review screen."""
    if not profile.get("legacy"):
        raise ValueError("pre-save test requires a bundled legacy code")
    references = [reference for reference in profile["candidate_references"]
                  if reference["state"].get("power") == "on"
                  and reference["state"].get("temperature") is not None]
    cool = [reference for reference in references if reference["state"].get("mode") == "cool"]
    family = cool or references
    if not family:
        raise ValueError("codebook has no full-state command to test")
    first = family[0]["state"]
    family = sorted((reference for reference in family
                     if all(reference["state"].get(field) == first.get(field)
                            for field in ("mode", "fan", "swing"))),
                    key=lambda reference: reference["state"]["temperature"])
    if action == "test_off":
        reference = next((reference for reference in profile["candidate_references"]
                          if reference["state"].get("power") == "off"), None)
    elif action == "test_lower":
        reference = family[0]
    elif action == "test_higher":
        reference = family[-1]
    elif action == "test_on":
        reference = family[len(family) // 2]
    else:
        raise ValueError("unknown test action")
    if reference is None:
        raise ValueError("codebook has no OFF command to test")
    command = profile["data"]["commands"]
    for key in reference["number"].split("/"):
        command = command[key]
    if not isinstance(command, str):
        raise ValueError("codebook test command is not Broadlink Base64")
    state = reference["state"]
    label = "OFF" if state.get("power") == "off" else "/".join(
        str(state.get(field)) for field in ("mode", "fan", "swing", "temperature") if state.get(field) is not None)
    return command, label, state


def profile_test_command(profile, action):
    """Compatibility wrapper for callers that only need the TX payload."""
    command, label, _ = profile_test_reference(profile, action)
    return command, label


def verify_labeled_holdout(state, reference_signal, holdout_signal):
    """Require the second independently captured frame to match the labeled reference."""
    reference = {"number": 1, "state": state,
                 "timings_us": signed_timings(signal(reference_signal)["timings"]),
                 "source": "verified", "applyable": True}
    timings = signed_timings(signal(holdout_signal)["timings"])
    return match(timings, compile_references([reference]), absolute_us=100, relative=.15, margin=.25)


def write_verified_overlay(config_dir, code, state, reference_signal, remote_model=None, holdout_signal=None):
    """Create one verified overlay without replacing an existing user's captures."""
    if type(code) != int or code <= 0 or not isinstance(state, dict):
        raise ValueError("overlay: invalid code/state")
    signal(reference_signal)  # Validate before creating an irreversible user file.
    if holdout_signal is not None:
        signal(holdout_signal)
    path = Path(config_dir) / "javis_ir" / "feedback" / "climate" / f"{code}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"formatVersion": 1, "deviceCode": code,
               "createdAt": datetime.now(timezone.utc).isoformat(),
               "samples": [{"state": state, "signal": reference_signal,
                            "capturedAt": datetime.now(timezone.utc).isoformat(),
                            "verification": "reference"}]}
    if isinstance(remote_model, str) and remote_model.strip():
        payload["remoteModel"] = remote_model.strip()
    if holdout_signal is not None:
        payload["holdout"] = {"state": state, "signal": holdout_signal,
                              "capturedAt": datetime.now(timezone.utc).isoformat(),
                              "verification": "matched"}
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as err:
        raise ValueError("overlay already exists; do not overwrite captures") from err
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, separators=(",", ":"))
        file.write("\n")
    return path


def match_bundled_manufacturer(manufacturer, timings_us, *, limit=3):
    """Rank TX-derived candidates within one brand; never select or apply a code."""
    if not isinstance(manufacturer, str) or not manufacturer or not 1 <= limit <= 10:
        raise ValueError("manufacturer/limit: invalid")
    tuning = {"absolute_us": 100, "relative": .15, "margin": .25}
    matches, skipped, checked = [], [], 0
    for item in bundled_catalog():
        if item["manufacturer"] != manufacturer:
            continue
        checked += 1
        try:
            compiled = compile_broadlink_codebook(item["device_code"])
            result = match(timings_us, compile_references(compiled["candidate_references"]), **tuning)
        except ValueError:
            skipped.append(item["device_code"])
            continue
        if result["status"] == "matched":
            best = result["candidates"][0]
            matches.append({"device_code": item["device_code"], "state": best["state"],
                            "worst": best["worst"], "applyable": best["applyable"]})
    matches.sort(key=lambda item: (item["worst"], item["device_code"]))
    status = "unknown" if not matches else "candidate"
    if len(matches) > 1 and matches[1]["worst"] - matches[0]["worst"] <= tuning["margin"]:
        status = "ambiguous"
    return {"status": status, "source": "candidate", "manufacturer": manufacturer,
            "state": matches[0]["state"] if status == "candidate" else None,
            "candidates": matches[:limit], "checked_codes": checked,
            "skipped_codes": skipped}


def broadlink_tx(value):
    """Validate a legacy Broadlink IR packet before using its existing Tuya encoder."""
    if not isinstance(value, str) or len(value) > 12000:
        raise ValueError("tx: expected bounded Broadlink Base64")
    try:
        packet = base64.b64decode(value, validate=True)
        if len(packet) < 8 or packet[:2] != b"\x26\x00":
            raise ValueError("tx: expected Broadlink IR packet")
        length = int.from_bytes(packet[2:4], "little")
        if length < 3 or length > 8192 or len(packet) < 4 + length:
            raise ValueError("tx: invalid Broadlink packet length")
        raw = normalize_broadlink_raw(get_raw_from_broadlink(packet.hex()))
        if not 3 <= len(raw) <= MAX_PULSES:
            raise ValueError("tx: invalid Broadlink timings length")
        return encode_ir(value)
    except (ValueError, binascii.Error, IndexError, OverflowError, AssertionError) as err:
        raise ValueError("tx: invalid Broadlink IR code") from err


def number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def signed_timings(value):
    if (not isinstance(value, list) or not 3 <= len(value) <= MAX_PULSES
            or any(type(t) != int or not 0 < abs(t) <= 65535
                   or (t > 0) != (i % 2 == 0) for i, t in enumerate(value))):
        raise ValueError("timings: expected alternating integer marks/spaces, starting positive")
    return [abs(t) for t in value]


def signal(value, *, tx=False):
    if not isinstance(value, dict):
        raise ValueError("signal: expected object")
    signed_timings(value.get("timings"))
    if type(value.get("modulation")) != int or not 1000 <= value["modulation"] <= 100000:
        raise ValueError("modulation: expected Hz in 1000..100000")
    if tx and (set(value) - {"timings", "modulation", "repeat_count"}
               or type(value.get("repeat_count", 0)) != int
               or not 0 <= value.get("repeat_count", 0) <= 10):
        raise ValueError("tx: invalid fields/repeat_count")
    return value


def validate_profile(data):
    """Require a rectangular state matrix; nullable TX explicitly means RX-only."""
    if not isinstance(data, dict) or type(data.get("formatVersion")) != int or data["formatVersion"] != 2:
        raise ValueError("formatVersion: expected 2")
    if data.get("supportedController") != CONTROLLER or data.get("commandsEncoding") != "RawTimings":
        raise ValueError("supportedController/commandsEncoding: expected ZS06/RawTimings")
    tx_encoding = data.get("txEncoding", "RawTimings")
    if tx_encoding not in ("RawTimings", "BroadlinkBase64"):
        raise ValueError("txEncoding: expected RawTimings or BroadlinkBase64")
    for field in ("manufacturer", "provenance", "coverage"):
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise ValueError(f"{field}: required text")
    if (not isinstance(data.get("supportedModels"), list) or not data["supportedModels"]
            or not all(isinstance(x, str) and x for x in data["supportedModels"])):
        raise ValueError("supportedModels: required names")
    low, high, step = (data.get(k) for k in ("minTemperature", "maxTemperature", "precision"))
    if not number(low, 10, 40) or not number(high, low, 40) or type(step) not in (int, float) or step not in (0.5, 1):
        raise ValueError("temperature: expected 10..40 Celsius, step 0.5 or 1")
    count = (high-low)/step
    if not count.is_integer():
        raise ValueError("temperature: max must align with precision")
    modes, fans = data.get("operationModes"), data.get("fanModes")
    if (not isinstance(modes, list) or not modes or not all(isinstance(m, str) for m in modes) or len(set(modes)) != len(modes)
            or any(m not in ("cool", "heat", "auto", "heat_cool", "dry", "fan_only") for m in modes)):
        raise ValueError("operationModes: unsupported HVAC mode")
    if (not isinstance(fans, list) or not fans or not all(isinstance(f, str) for f in fans) or len(set(fans)) != len(fans)
            or any(f not in ("auto", "low", "medium", "high", "mid") for f in fans)):
        raise ValueError("fanModes: invalid")
    if data.get("swingModes"):
        raise ValueError("swingModes: not supported by v2 slice")
    feedback = data.get("feedback", {})
    if not isinstance(feedback, dict) or type(feedback.get("enabled", False)) != bool:
        raise ValueError("feedback.enabled: expected boolean")
    tuning = feedback.get("matcher", {"absolute_us": 100, "relative": .15, "margin": .25})
    if (not isinstance(tuning, dict) or set(tuning) != {"absolute_us", "relative", "margin"}
            or not number(tuning["absolute_us"], 1, 1000)
            or not number(tuning["relative"], 0, 1) or not number(tuning["margin"], 0, 10)):
        raise ValueError("feedback.matcher: invalid exploratory parameters")
    commands = data.get("commands")
    if not isinstance(commands, dict) or set(commands) != {"off", *modes}:
        raise ValueError("commands: expected off and declared modes")
    leaves = [(commands["off"], {"power": "off", "mode": None, "fan": None, "temperature": None})]
    temperatures = [format(low + i*step, "g") for i in range(int(count)+1)]
    used_fans = set()
    for mode in modes:
        if (not isinstance(commands[mode], dict) or not commands[mode]
                or not set(commands[mode]) <= set(fans)):
            raise ValueError(f"commands.{mode}: invalid fan matrix")
        used_fans.update(commands[mode])
        for fan in commands[mode]:
            grid = commands[mode][fan]
            if not isinstance(grid, dict) or set(grid) != set(temperatures):
                raise ValueError(f"commands.{mode}.{fan}: incomplete temperature matrix")
            for temp in temperatures:
                leaves.append((grid[temp], {"power": "on", "mode": mode, "fan": fan,
                                          "temperature": float(temp)}))
    if used_fans != set(fans):
        raise ValueError("fanModes: every declared fan must be used")
    references, tx_flags, waveforms = [], set(), {}
    for leaf, state in leaves:
        if not isinstance(leaf, dict) or "tx" not in leaf:
            raise ValueError("command: explicit tx (signal or null) required")
        tx_flags.add(leaf["tx"] is not None)
        if leaf["tx"] is not None:
            if tx_encoding == "BroadlinkBase64":
                broadlink_tx(leaf["tx"])
            else:
                signal(leaf["tx"], tx=True)
        samples = leaf.get("rxSamples", [])
        if not isinstance(samples, list) or (leaf["tx"] is None and not samples):
            raise ValueError("rxSamples: RX-only command needs references")
        for sample in samples:
            raw = signed_timings(signal(sample)["timings"])
            preserve_temperature = sample.get("preserveTemperature", False)
            if (type(preserve_temperature) != bool
                    or preserve_temperature and state["mode"] != "fan_only"):
                raise ValueError("preserveTemperature: only valid for fan_only RX")
            ignored = sample.get("ignorePulses", [])
            if (not isinstance(ignored, list) or len(ignored) > 32
                    or any(type(i) != int or not 0 <= i < len(raw) for i in ignored)
                    or len(set(ignored)) != len(ignored) or len(ignored) >= len(raw)):
                raise ValueError("ignorePulses: invalid zero-based indexes")
            rx_state = {**state, "temperature": None} if preserve_temperature else state
            ref = dict(number=len(references)+1, state=rx_state, timings_us=raw,
                       ignore_pulses=tuple(ignored), source="verified", applyable=True,
                       preserve_fields=[field for field in ("fan", "swing", "temperature")
                                        if rx_state.get(field) is None])
            key = tuple(raw)
            if key in waveforms and waveforms[key] != state_key(ref):
                raise ValueError("rxSamples: identical waveform has conflicting states")
            waveforms[key] = state_key(ref)
            references.append(ref)
            if len(references) > MAX_REFERENCES:
                raise ValueError("rxSamples: too many references")
    if len(tx_flags) != 1:
        raise ValueError("tx: use a complete TX matrix or an entirely RX-only profile")
    # No profile/fixture labels are inferred from the matcher.
    match_index = compile_references(references)
    probe_code = data.get("experimentalRxCodebook")
    probe = (compile_broadlink_codebook(probe_code) if probe_code is not None else
             {"references": [], "candidate_references": [], "invalid": [], "conflicts": []})
    return {"data": data, "references": references, "matcher": tuning,
            "probe_references": probe["references"], "probe_invalid": probe["invalid"],
            "probe_candidate_references": probe["candidate_references"],
            "probe_conflicts": probe["conflicts"],
            "match_index": match_index,
            "probe_match_index": compile_references(probe["references"]),
            "tx_encoding": tx_encoding,
            "tx_enabled": True in tx_flags}


def load_profile(config_dir, device_code):
    if type(device_code) != int or device_code <= 0:
        raise ValueError("device_code: expected positive integer")
    # 90001 was the pre-M6 local v2 profile. Keep it as an explicit compatibility
    # escape hatch; every normal code is compiled from the bundled library.
    if device_code != 90001:
        return compile_legacy_profile(config_dir, device_code)
    path = Path(config_dir) / "javis_ir" / "codes" / "climate" / f"{device_code}.json"
    try:
        with path.open("rb") as file:
            content = file.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return compile_legacy_profile(config_dir, device_code)
    if len(content) > MAX_BYTES:
        raise ValueError("profile exceeds 2 MB")
    try:
        return validate_profile(json.loads(content))
    except (KeyError, TypeError, AttributeError, RecursionError) as err:
        raise ValueError("profile: invalid structure") from err
