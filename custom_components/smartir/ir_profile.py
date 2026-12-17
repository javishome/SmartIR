"""Bounded v2 profile loader. RX references never fall back to TX templates."""
import base64
import binascii
from collections import OrderedDict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import threading
import zipfile

from .ir_auto_decoder import compile_auto_decoder, decode_auto_protocol
from .ir_matcher import compile_references, match, state_key
from .ir_decoder import decode_ac_ir, infer_profile_protocols
from .broadlink2tuya import decode_broadlink_bytes, encode_ir
from .codes_loader import BUILTIN_ZIP_PATH, codebook_cache_signature, list_climate_catalog, load_codebook_text

CONTROLLER = "Zigbee2MQTT-ZS06"
MAX_BYTES = 2_000_000
MAX_PULSES = 4096  # Software bound, not a measured hardware limit.
MAX_REFERENCES = 256
MAX_CODEBOOK_REFERENCES = 4096
MAX_MATCH_CACHE = 128
HA_MODES = {"cool", "heat", "auto", "heat_cool", "dry", "fan_only"}

_MATCH_CACHE_LOCK = threading.Lock()
_MATCH_CODEBOOK_CACHE: OrderedDict[tuple, dict | None] = OrderedDict()
_CACHE_MISS = object()
_UNSET = object()


def bundled_catalog():
    """Small UI catalog; only TX formats the ZS06 can send today."""
    return list_climate_catalog()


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
                if mode == "fan_only" and isinstance(grid, str):
                    yield f"{mode}/{fan}", {"power": "on", "mode": mode, "fan": fan, "temperature": None}, grid
                else:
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


def _normalize_broadlink_b64(value: str) -> str:
    """Normalize whitespace and Base64 padding in legacy Broadlink IR strings."""
    cleaned = "".join(value.split()).rstrip("=")
    if not cleaned or len(cleaned) % 4 == 1:
        raise ValueError("invalid Broadlink Base64 length")
    return cleaned + ("=" * ((-len(cleaned)) % 4))


def compile_broadlink_codebook(code, *, _zf=None):
    """Compile one bundled Broadlink codebook; decoded TX is candidate-only."""
    if type(code) != int or code <= 0:
        raise ValueError("experimentalRxCodebook: expected positive integer")
    raw_text = load_codebook_text("climate", code, _zf=_zf)
    if raw_text is None:
        raise ValueError(f"experimentalRxCodebook: code {code} not found")
    source = json.loads(raw_text)
    if source.get("supportedController") != "Broadlink" or source.get("commandsEncoding") != "Base64":
        raise ValueError("experimentalRxCodebook: expected Broadlink Base64 library")
    references, invalid, decoded_cache, groups = [], [], {}, {}
    for name, state, command in _codebook_leaves(source.get("commands")):
        try:
            if state is None or not isinstance(command, str):
                raise ValueError("unsupported command shape")
            raw = decoded_cache.get(command)
            if raw is None:
                packet = base64.b64decode(command, validate=True)
                if len(packet) < 8 or packet[:2] != b"\x26\x00":
                    raise ValueError("invalid packet header")
                length = int.from_bytes(packet[2:4], "little")
                if not 3 <= length <= 8192 or len(packet) < 4 + length:
                    raise ValueError("invalid packet length")
                raw = normalize_broadlink_raw(decode_broadlink_bytes(packet))
                if not 3 <= len(raw) <= MAX_PULSES:
                    raise ValueError("invalid timings length")
                decoded_cache[command] = raw
        except (ValueError, TypeError, binascii.Error, IndexError, OverflowError):
            invalid.append(name)
            continue
        ref_obj = {"number": name, "state": state, "timings_us": raw,
                   "source": "candidate", "applyable": state["mode"] in HA_MODES}
        references.append(ref_obj)
        key = tuple(raw)
        grp = groups.get(key)
        if grp is None:
            if len(groups) >= MAX_CODEBOOK_REFERENCES:
                raise ValueError("experimentalRxCodebook: too many unique references")
            groups[key] = [ref_obj]
        else:
            grp.append(ref_obj)
    if not references:
        raise ValueError("experimentalRxCodebook: invalid number of references")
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
        normalized_state = {
            "power": state["power"],
            "mode": state.get("mode"),
            "fan": state.get("fan"),
            "swing": state.get("swing"),
            "temperature": state.get("temperature"),
        }
        preserve = [field for field in ("fan", "swing", "temperature") if normalized_state[field] is None]
        references.append({"number": index, "state": normalized_state, "timings_us": raw,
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
    protocols = infer_profile_protocols(compiled["candidate_references"])
    auto_decoder = None if protocols else compile_auto_decoder(compiled["candidate_references"])
    return {"data": source, "references": references,
            "candidate_references": compiled["candidate_references"],
            "candidate_invalid": compiled["invalid"], "candidate_conflicts": compiled["conflicts"],
            "match_index": compile_references(references),
            "candidate_match_index": compile_references(compiled["candidate_references"]),
            "protocols": protocols,
            "auto_decoder": auto_decoder,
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


def _normalize_match_timings(value):
    """Accept unsigned timings or signed Z2M timings and return positive ints."""
    if not isinstance(value, list) or not value:
        return None
    if any(type(t) in (int, float) and math.isfinite(t) and t < 0 for t in value):
        try:
            return signed_timings(value)
        except ValueError:
            return None
    if not all(type(t) in (int, float) and math.isfinite(t) and 0 < t <= 65535 for t in value):
        return None
    return [int(round(t)) if isinstance(t, float) else t for t in value]


def _strip_wakeup_preamble(timings_us):
    """Strip an optional leading short wake-up burst before a >=12ms inter-frame gap."""
    for i in range(1, min(16, len(timings_us)), 2):
        if timings_us[i] >= 12000:
            if all(timings_us[j] < 1200 for j in range(0, i, 2)) and len(timings_us) - (i + 1) >= 21:
                return timings_us[i + 1:]
            break
    return timings_us


def _samsung_2sec_core(core):
    """Collapse a 3-section Samsung Power-ON core (347 pulses) to its 2-section state core (231 pulses)."""
    if (len(core) != 347
            or not all(2000 <= core[i] <= 4000 and 7000 <= core[i + 1] <= 11000 for i in (0, 116, 232))
            or not all(1500 <= core[g] <= 10000 for g in (115, 231))):
        return core
    decoded = decode_ac_ir(core)
    if decoded and decoded.get("protocol") == "Samsung-AC" and decoded.get("checksum_ok") and decoded.get("power") == "ON":
        return core[:116] + core[232:]
    return core


def _diff_space_indices(a, b, absolute_us=100, relative=0.15):
    """Return space-pulse indices that clearly flipped between two equal-length frames."""
    if len(a) != len(b):
        return None
    return frozenset(
        i for i in range(1, len(a), 2)
        if abs(a[i] - b[i]) > 1.5 * (absolute_us + relative * (a[i] if a[i] < b[i] else b[i]))
    )


def _best_temp_delta_jaccard(obs_diff, core_len, refs_with_core):
    """Score how closely a 2-press Temp+ bit delta matches adjacent codebook temperatures."""
    by_family = {}
    for ref, core in refs_with_core:
        state = ref["state"]
        if state.get("power") == "on" and state.get("temperature") is not None and len(core) == core_len:
            family = (state.get("mode"), state.get("fan"), state.get("swing"))
            by_family.setdefault(family, {})[state["temperature"]] = core
    best_jacc = 0.0
    for tmap in by_family.values():
        for temp, raw_a in tmap.items():
            for step in (1.0, 0.5):
                raw_b = tmap.get(temp + step)
                if raw_b is None:
                    continue
                cdiff = _diff_space_indices(raw_a, raw_b)
                if not cdiff:
                    continue
                jacc = len(obs_diff & cdiff) / len(obs_diff | cdiff)
                if jacc > best_jacc:
                    best_jacc = jacc
    return best_jacc


def clear_match_cache():
    """Clear the bounded LRU cache of compiled codebook match indexes."""
    with _MATCH_CACHE_LOCK:
        _MATCH_CODEBOOK_CACHE.clear()


def _get_match_entry(code, *, _zf=None):
    """Return cached compiled/indexed codebook entry for matching, or None if unusable."""
    sig = codebook_cache_signature("climate", code)
    key = (code, sig)
    with _MATCH_CACHE_LOCK:
        cached = _MATCH_CODEBOOK_CACHE.get(key, _CACHE_MISS)
        if cached is not _CACHE_MISS:
            _MATCH_CODEBOOK_CACHE.move_to_end(key)
            return cached

    try:
        compiled = compile_broadlink_codebook(code, _zf=_zf)
    except ValueError:
        entry = None
    else:
        by_raw_len, by_core_len = {}, {}
        refs_with_canon = []
        cand_refs = compiled["candidate_references"]
        for ref in cand_refs:
            raw = ref["timings_us"]
            core = _strip_wakeup_preamble(raw)
            canon = _samsung_2sec_core(core)
            refs_with_canon.append((ref, canon))
            by_raw_len.setdefault(len(raw), []).append((ref, raw, core))
            by_core_len.setdefault(len(core), []).append((ref, raw, core))
            if canon is not core:
                by_core_len.setdefault(len(canon), []).append((ref, raw, canon))
        entry = {
            "candidate_references": cand_refs,
            "by_raw_len": by_raw_len,
            "by_core_len": by_core_len,
            "refs_with_canon": refs_with_canon,
            "protocols": _UNSET,
            "auto_decoder": _UNSET,
        }

    with _MATCH_CACHE_LOCK:
        existing = _MATCH_CODEBOOK_CACHE.get(key, _CACHE_MISS)
        if existing is not _CACHE_MISS:
            _MATCH_CODEBOOK_CACHE.move_to_end(key)
            return existing
        _MATCH_CODEBOOK_CACHE[key] = entry
        if len(_MATCH_CODEBOOK_CACHE) > MAX_MATCH_CACHE:
            _MATCH_CODEBOOK_CACHE.popitem(last=False)
    return entry


def warm_manufacturer_match_cache(manufacturer):
    """Pre-compile and cache codebooks for one manufacturer using a shared ZipFile."""
    if not isinstance(manufacturer, str) or not manufacturer.strip():
        return 0
    mfr_lower = manufacturer.strip().lower()
    items = [item for item in bundled_catalog() if item["manufacturer"].strip().lower() == mfr_lower]
    if not items:
        return 0
    zf = zipfile.ZipFile(BUILTIN_ZIP_PATH, "r") if BUILTIN_ZIP_PATH.is_file() else None
    loaded = 0
    try:
        for item in items:
            if _get_match_entry(item["device_code"], _zf=zf) is not None:
                loaded += 1
    finally:
        if zf is not None:
            zf.close()
    return loaded


def _score_frame_against_refs(rx, rx_core, by_raw_len, by_core_len, tuning, *, rx_canon=None):
    """Match one frame against raw lengths first, then wake-up-stripped and canonical core lengths."""
    abs_us, rel = tuning["absolute_us"], tuning["relative"]
    mul_rel = 1.0 + rel
    inv_rel = 1.0 / mul_rel
    h_mul = 1.0 + 1.5 * rel
    h_inv = 1.0 / h_mul
    best = None
    passes = [(False, rx, by_raw_len), (True, rx_core, by_core_len)]
    if rx_canon is not None and rx_canon is not rx_core:
        passes.append((True, rx_canon, by_core_len))
    for is_core, target, idx_map in passes:
        n = len(target)
        pool = idx_map.get(n)
        if not pool or n < 3:
            continue
        max_marks = max(1, n // 40)
        max_tot = int(n * 0.15)
        best_tot = max_tot
        t0, t1 = target[0], target[1]
        h0_lo = (t0 - 1.5 * abs_us) * h_inv - 1e-9
        h0_hi = t0 * h_mul + 1.5 * abs_us + 1e-9
        h1_lo = (t1 - 1.5 * abs_us) * h_inv - 1e-9
        h1_hi = t1 * h_mul + 1.5 * abs_us + 1e-9
        lo = [(t - abs_us) * inv_rel - 1e-9 for t in target]
        hi = [t * mul_rel + abs_us + 1e-9 for t in target]
        pfx = min(16, n)
        skip_same_raw = is_core and (target is rx)
        for ref, raw, core in pool:
            cand = core if is_core else raw
            if skip_same_raw and cand is raw:
                continue
            c0, c1 = cand[0], cand[1]
            if c0 < h0_lo or c0 > h0_hi or c1 < h1_lo or c1 > h1_hi:
                continue
            limit_tot = best_tot
            mark_fails = space_fails = 0
            # Prefix-first fast rejection over the first pfx pulses (always <= 16)
            i = 0
            while i + 1 < pfx:
                cm = cand[i]
                if cm < lo[i] or cm > hi[i]:
                    mark_fails += 1
                cs = cand[i + 1]
                if cs < lo[i + 1] or cs > hi[i + 1]:
                    space_fails += 1
                i += 2
            if i < pfx:
                cm = cand[i]
                if cm < lo[i] or cm > hi[i]:
                    mark_fails += 1
            if mark_fails > max_marks or (mark_fails + space_fails) > 2 or (mark_fails + space_fails) > limit_tot:
                continue

            # Fast remaining scan without per-pulse division/min/abs
            j = pfx
            even_end = n - 1
            while j < even_end:
                cm = cand[j]
                if cm < lo[j] or cm > hi[j]:
                    mark_fails += 1
                    if mark_fails > max_marks:
                        break
                cs = cand[j + 1]
                if cs < lo[j + 1] or cs > hi[j + 1]:
                    space_fails += 1
                if mark_fails + space_fails > limit_tot:
                    break
                j += 2
            else:
                if j == even_end:
                    cm = cand[j]
                    if cm < lo[j] or cm > hi[j]:
                        mark_fails += 1
                if mark_fails > max_marks or (mark_fails + space_fails) > limit_tot:
                    continue

                # Exact verification & worst_pass computation only for gate-passing candidates
                ex_mark = ex_space = pfx_fails = 0
                worst_pass = 0.0
                for k in range(n):
                    a, b = target[k], cand[k]
                    diff = abs(a - b)
                    thr = abs_us + rel * (a if a < b else b)
                    if diff > thr:
                        if k < pfx:
                            pfx_fails += 1
                            if pfx_fails > 2:
                                break
                        if k % 2 == 0:
                            ex_mark += 1
                            if ex_mark > max_marks:
                                break
                        else:
                            ex_space += 1
                        if ex_mark + ex_space > limit_tot:
                            break
                    else:
                        err = diff / thr
                        if err > worst_pass:
                            worst_pass = err
                else:
                    tot = ex_mark + ex_space
                    similarity = 1.0 - tot / n
                    diff_len_core = is_core and len(raw) != len(rx)
                    core_penalty = 1 if diff_len_core else 0
                    is_exact = (tot == 0 and not diff_len_core)
                    cand_score = (tot, core_penalty, worst_pass, similarity, is_exact, ref)
                    if best is None or cand_score[:3] < best[:3]:
                        best = cand_score
                        best_tot = tot
        if best is not None and not is_core and best[0] == 0:
            break
    if best is None:
        return None
    return {
        "total_fails": best[0],
        "worst": best[2],
        "similarity": best[3],
        "is_exact": best[4],
        "ref": best[5],
    }


def match_bundled_manufacturer(manufacturer, timings_us, *, limit=3, extra_timings_us=()):
    """Rank TX-derived candidates within one brand; never select or apply a code."""
    if not isinstance(manufacturer, str) or not manufacturer.strip() or not 1 <= limit <= 10:
        raise ValueError("manufacturer/limit: invalid")
    if isinstance(extra_timings_us, (str, bytes, dict)):
        raise ValueError("extra_timings_us: expected sequence of timing lists")
    mfr_clean = manufacturer.strip()
    primary = _normalize_match_timings(timings_us)
    if primary is None:
        return {"status": "unknown", "source": "candidate", "manufacturer": mfr_clean,
                "state": None, "candidates": [], "checked_codes": 0,
                "skipped_codes": [], "reason": "invalid_timings", "captured_frames": 0,
                "decoded": None}
    raw_frames = [primary]
    for extra in extra_timings_us:
        norm = _normalize_match_timings(extra)
        if norm is not None:
            raw_frames.append(norm)
    frames = [
        (frame, core, _samsung_2sec_core(core))
        for frame in raw_frames
        for core in (_strip_wakeup_preamble(frame),)
    ]
    target_lens = {len(seq) for triple in frames for seq in triple}
    decoded = decode_ac_ir(raw_frames[-1])
    detected_brand = decoded["brand"] if (decoded and decoded.get("checksum_ok")) else None
    detected_protocol = decoded["protocol"] if (decoded and decoded.get("checksum_ok")) else None

    tuning = {"absolute_us": 100, "relative": .15, "margin": .25}
    matches, skipped, checked = [], [], 0
    mfr_lower = mfr_clean.lower()
    brand_items = [item for item in bundled_catalog() if item["manufacturer"].strip().lower() == mfr_lower]
    zf = zipfile.ZipFile(BUILTIN_ZIP_PATH, "r") if BUILTIN_ZIP_PATH.is_file() else None
    try:
        for item in brand_items:
            checked += 1
            entry = _get_match_entry(item["device_code"], _zf=zf)
            if entry is None:
                skipped.append(item["device_code"])
                continue
            by_raw_len = entry["by_raw_len"]
            by_core_len = entry["by_core_len"]
            if not any(length in by_raw_len or length in by_core_len for length in target_lens):
                continue

            frame_hits = []
            for rx, rx_core, rx_canon in frames:
                hit = _score_frame_against_refs(rx, rx_core, by_raw_len, by_core_len, tuning, rx_canon=rx_canon)
                if hit is not None:
                    frame_hits.append(hit)
            if not frame_hits:
                continue

            matched_frames = len(frame_hits)
            failed_pulses = sum(hit["total_fails"] for hit in frame_hits)
            similarity = sum(hit["similarity"] for hit in frame_hits) / matched_frames
            worst = max(hit["worst"] for hit in frame_hits)
            match_type = (
                "exact"
                if matched_frames == len(frames) and all(hit["is_exact"] for hit in frame_hits)
                else "protocol"
            )
            delta_match = 0.0
            if len(frames) >= 2 and matched_frames >= 2:
                obs_diff = _diff_space_indices(frames[0][2], frames[1][2],
                                               tuning["absolute_us"], tuning["relative"])
                if obs_diff:
                    delta_match = _best_temp_delta_jaccard(obs_diff, len(frames[0][2]), entry["refs_with_canon"])
            protocols = entry["protocols"]
            if protocols is _UNSET:
                protocols = infer_profile_protocols(entry["candidate_references"])
                entry["protocols"] = protocols
            proto_match = bool(detected_protocol and detected_protocol in protocols)
            is_custom = bool(item.get("custom", False))
            if detected_protocol is None and is_custom and not proto_match:
                auto_dec = entry["auto_decoder"]
                if auto_dec is _UNSET:
                    auto_dec = compile_auto_decoder(entry["candidate_references"])
                    entry["auto_decoder"] = auto_dec
                if auto_dec is not None and all(decode_auto_protocol(frame, auto_dec) is not None for frame in raw_frames):
                    proto_match = True
            best_ref = frame_hits[-1]["ref"]
            matches.append({
                "device_code": item["device_code"],
                "state": best_ref["state"],
                "worst": worst,
                "applyable": best_ref["applyable"],
                "match_type": match_type,
                "similarity": round(similarity, 4),
                "failed_pulses": failed_pulses,
                "matched_frames": matched_frames,
                "delta_match": round(delta_match, 3),
                "custom": is_custom,
                "proto_match": proto_match,
            })
    finally:
        if zf is not None:
            zf.close()

    def _is_custom_priority(entry):
        return (
            entry["custom"]
            and entry["matched_frames"] == len(frames)
            and (entry["proto_match"] or entry["match_type"] == "exact" or entry["similarity"] >= 0.98)
        )

    matches.sort(key=lambda item: (
        -item["matched_frames"],
        0 if _is_custom_priority(item) else 1,
        0 if item["proto_match"] else 1,
        0 if item["match_type"] == "exact" else 1,
        round(1.0 - item["similarity"], 4),
        -round(item["delta_match"], 2),
        item["worst"],
        item["device_code"],
    ))
    if not matches:
        status = "unknown"
    elif matches[0]["match_type"] == "exact":
        if (len(matches) > 1 and matches[1]["match_type"] == "exact"
                and matches[1]["matched_frames"] == matches[0]["matched_frames"]
                and _is_custom_priority(matches[1]) == _is_custom_priority(matches[0])
                and matches[1]["worst"] - matches[0]["worst"] <= tuning["margin"]):
            status = "ambiguous"
        else:
            status = "candidate"
    else:
        status = "protocol"
    return {"status": status, "source": "candidate", "manufacturer": mfr_clean,
            "state": matches[0]["state"] if status == "candidate" else None,
            "candidates": matches[:limit], "checked_codes": checked,
            "skipped_codes": skipped, "captured_frames": len(frames),
            "detected_brand": detected_brand, "detected_protocol": detected_protocol,
            "decoded": decoded}


def broadlink_tx(value):
    """Validate a legacy Broadlink IR packet before using its existing Tuya encoder."""
    if not isinstance(value, str) or len(value) > 12000:
        raise ValueError("tx: expected bounded Broadlink Base64")
    try:
        normalized = _normalize_broadlink_b64(value)
        packet = base64.b64decode(normalized, validate=True)
        if len(packet) < 8 or packet[:2] != b"\x26\x00":
            raise ValueError("tx: expected Broadlink IR packet")
        length = int.from_bytes(packet[2:4], "little")
        if length < 3 or length > 8192 or len(packet) < 4 + length:
            raise ValueError("tx: invalid Broadlink packet length")
        raw = normalize_broadlink_raw(decode_broadlink_bytes(packet))
        if not 3 <= len(raw) <= MAX_PULSES:
            raise ValueError("tx: invalid Broadlink timings length")
        return encode_ir(normalized)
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
            "protocols": frozenset(),
            "auto_decoder": None,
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
