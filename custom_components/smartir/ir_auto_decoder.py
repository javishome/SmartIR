"""Zero-config bit-field auto-decoder inferred directly from SmartIR codebooks."""

from __future__ import annotations

from collections import Counter, defaultdict
import math
import statistics

_HA_MODES = frozenset({"cool", "heat", "auto", "heat_cool", "dry", "fan_only"})


def _normalize_timings(timings: list) -> list[int] | None:
    """Validate and convert signed Z2M timings or unsigned timings to positive ints."""
    if not isinstance(timings, list) or len(timings) < 3:
        return None
    has_neg = any(type(t) in (int, float) and math.isfinite(t) and t < 0 for t in timings)
    if has_neg:
        out = []
        for idx, val in enumerate(timings):
            if type(val) != int or not 0 < abs(val) <= 65535 or (val > 0) != (idx % 2 == 0):
                return None
            out.append(abs(val))
        return out
    out = []
    for val in timings:
        if type(val) not in (int, float) or not math.isfinite(val) or not 0 < val <= 65535:
            return None
        out.append(int(round(val)))
    return out


def _strip_wakeup_preamble(timings_us: list[int]) -> list[int]:
    """Strip an optional leading short wake-up burst before a >=12ms inter-frame gap."""
    for i in range(1, min(16, len(timings_us)), 2):
        if timings_us[i] >= 12000:
            if all(timings_us[j] < 1200 for j in range(0, i, 2)) and len(timings_us) - (i + 1) >= 21:
                return timings_us[i + 1:]
            break
    return timings_us


def _kmeans2(vals: list[int]) -> tuple[float, float, float] | None:
    """Split pulse widths at one position into two well-separated clusters (0 vs 1)."""
    lo, hi = min(vals), max(vals)
    if hi < lo * 1.48 or hi - lo < 240:
        return None
    min_cluster = 1 if len(vals) <= 4 else max(2, int(len(vals) * 0.02))
    c1, c2 = float(lo), float(hi)
    g1: list[int] = []
    g2: list[int] = []
    for _ in range(12):
        g1 = [v for v in vals if abs(v - c1) <= abs(v - c2)]
        g2 = [v for v in vals if abs(v - c1) > abs(v - c2)]
        if len(g1) < min_cluster or len(g2) < min_cluster:
            return None
        nc1, nc2 = sum(g1) / len(g1), sum(g2) / len(g2)
        if abs(nc1 - c1) < 1.0 and abs(nc2 - c2) < 1.0:
            break
        c1, c2 = nc1, nc2
    if c2 < c1 * 1.42 or c2 - c1 < 260:
        return None
    mid = (c1 + c2) / 2.0
    margin = (c2 - c1) * 0.14
    amb = sum(1 for v in vals if abs(v - mid) < margin)
    if amb > max(1, len(vals) * 0.05):
        return None
    return (c1, c2, mid)


def _eval_subset(rows: list[tuple], bidxs: list[int] | tuple[int, ...]) -> float:
    counts: dict[tuple[int, ...], Counter] = defaultdict(Counter)
    for val, vec in rows:
        counts[tuple(vec[k] for k in bidxs)][val] += 1
    correct = sum(ctr.most_common(1)[0][1] for ctr in counts.values())
    return correct / len(rows)


def _discover_field(
    on_vecs: list[tuple[dict, tuple[int, ...]]],
    var_indices: list[int],
    field_name: str,
    subset_filter=None,
    min_purity: float = 0.95,
    max_bits: int | None = None,
) -> tuple:
    """Find minimal bitset and lookup table encoding one AC state field."""
    rows = [
        (ref["state"][field_name], vec)
        for ref, vec in on_vecs
        if ref["state"].get(field_name) is not None
        and (subset_filter is None or subset_filter(ref["state"]))
    ]
    vals = sorted({val for val, _ in rows}, key=str)
    if len(vals) < 2:
        return ("constant", vals[0] if vals else None, (), {})

    cand_bits = []
    for k in range(len(var_indices)):
        by_v: dict = defaultdict(Counter)
        tot_cnt: Counter = Counter()
        for val, vec in rows:
            bit = vec[k]
            by_v[val][bit] += 1
            tot_cnt[bit] += 1
        if len(tot_cnt) < 2:
            continue
        purity = sum(ctr.most_common(1)[0][1] for ctr in by_v.values()) / len(rows)
        dom_bits = {val: ctr.most_common(1)[0][0] for val, ctr in by_v.items()}
        if len(set(dom_bits.values())) < 2 or purity < min_purity:
            continue
        p1 = sum(1 for d in dom_bits.values() if d == 1) / len(dom_bits)
        ent = -(p1 * math.log2(p1) + (1.0 - p1) * math.log2(1.0 - p1)) if 0.0 < p1 < 1.0 else 0.0
        cand_bits.append((k, purity, ent))

    if not cand_bits:
        return ("unfactored", None, (), {})

    full_acc = _eval_subset(rows, [k for k, _, _ in cand_bits])
    chosen: list[int] = []
    remaining = list(cand_bits)
    while remaining:
        best_choice = None
        for item in remaining:
            k, pur, ent = item
            trial = chosen + [k]
            acc = _eval_subset(rows, trial)
            dist = min(abs(var_indices[k] - var_indices[c]) for c in chosen) if chosen else 0
            score = (round(acc, 6), round(pur, 4), -dist, round(ent, 4), -k)
            if best_choice is None or score > best_choice[0]:
                best_choice = (score, item, acc)
        _, picked, new_acc = best_choice
        chosen.append(picked[0])
        remaining.remove(picked)
        if new_acc >= full_acc - 1e-6 or (max_bits is not None and len(chosen) >= max_bits):
            break

    for k in list(chosen):
        if len(chosen) > 1:
            trial = [x for x in chosen if x != k]
            if _eval_subset(rows, trial) >= _eval_subset(rows, chosen) - 1e-6:
                chosen = trial

    if max_bits is not None and len(chosen) > max_bits:
        return ("unfactored", None, (), {})

    bit_idxs = tuple(sorted(chosen))
    counts_by_key: dict[tuple[int, ...], Counter] = defaultdict(Counter)
    for val, vec in rows:
        counts_by_key[tuple(vec[k] for k in bit_idxs)][val] += 1
    table = {}
    correct = 0
    for key, ctr in counts_by_key.items():
        best_v, cnt = ctr.most_common(1)[0]
        if cnt / sum(ctr.values()) >= 0.88:
            table[key] = best_v
            correct += cnt
    if correct / len(rows) < 0.92:
        return ("unfactored", None, (), {})
    return ("factored", round(correct / len(rows), 4), bit_idxs, table)


def _compile_length_model(dom_on: list[tuple[dict, list[int]]], off_refs: list[tuple[dict, list[int]]]) -> dict | None:
    dom_len = len(dom_on[0][1])
    if len(dom_on) < 2:
        return None

    var_positions: dict[int, tuple[float, float, float]] = {}
    const_medians: dict[int, float] = {}
    for idx in range(dom_len):
        col = [core[idx] for _, core in dom_on]
        split = _kmeans2(col)
        if split is not None:
            var_positions[idx] = split
        else:
            const_medians[idx] = statistics.median(col)

    even_vars = [idx for idx in var_positions if idx % 2 == 0]
    odd_vars = [idx for idx in var_positions if idx % 2 == 1]
    if len(odd_vars) >= 4 and 0 < len(even_vars) <= max(2, len(odd_vars) // 6):
        for idx in even_vars:
            var_positions.pop(idx)
            const_medians[idx] = statistics.median(core[idx] for _, core in dom_on)
    elif len(even_vars) >= 4 and 0 < len(odd_vars) <= max(2, len(even_vars) // 6):
        for idx in odd_vars:
            var_positions.pop(idx)
            const_medians[idx] = statistics.median(core[idx] for _, core in dom_on)

    if len(var_positions) < 1:
        return None

    parity_centers: dict[int, tuple[float, float, float]] = {}
    for parity in (0, 1):
        p_vars = [v for idx, v in var_positions.items() if idx % 2 == parity]
        if p_vars:
            c0_med = statistics.median(v[0] for v in p_vars)
            c1_med = statistics.median(v[1] for v in p_vars)
            parity_centers[parity] = (c0_med, c1_med, (c0_med + c1_med) / 2.0)

    struct_pulses: list[tuple[int, float]] = []
    const_bits: list[tuple[int, int, float]] = []
    for idx, med in const_medians.items():
        parity = idx % 2
        if parity in parity_centers:
            c0, c1, mid = parity_centers[parity]
            if med > c1 * 1.35 + 200:
                struct_pulses.append((idx, med))
            elif abs(med - c0) <= max(180.0, c0 * 0.45):
                const_bits.append((idx, 0, mid))
            elif abs(med - c1) <= max(250.0, c1 * 0.40):
                const_bits.append((idx, 1, mid))
            else:
                struct_pulses.append((idx, med))

    for parity in (0, 1):
        if parity not in parity_centers:
            p_meds = [(idx, med) for idx, med in const_medians.items() if idx % 2 == parity]
            if p_meds:
                base_mark = statistics.median(med for _, med in p_meds)
                for idx, med in p_meds:
                    if med > max(base_mark * 1.6, base_mark + 400):
                        struct_pulses.append((idx, med))

    struct_pulses.sort()
    const_bits.sort()

    subframe_stride = None
    if len(struct_pulses) >= 4 and struct_pulses[0][0] == 0 and struct_pulses[1][0] == 1:
        m0, m1 = struct_pulses[0][1], struct_pulses[1][1]
        for s_pos in range(2, len(struct_pulses) - 1):
            idx2, m2_0 = struct_pulses[s_pos]
            idx2_next, m2_1 = struct_pulses[s_pos + 1]
            if (idx2_next == idx2 + 1 and idx2 >= 20 and (idx2 - 1) % 2 == 1
                    and dom_len == 2 * idx2 - 1
                    and abs(m2_0 - m0) <= max(200.0, 0.25 * min(m2_0, m0))
                    and abs(m2_1 - m1) <= max(200.0, 0.25 * min(m2_1, m1))):
                subframe_stride = idx2
                break

    var_indices = sorted(var_positions)
    var_thresholds = tuple(var_positions[idx][2] for idx in var_indices)

    def extract_var_bits(core: list[int]) -> tuple[int, ...]:
        return tuple(1 if core[idx] > thr else 0 for idx, thr in zip(var_indices, var_thresholds))

    on_vecs = [(ref, extract_var_bits(core)) for ref, core in dom_on]

    by_family: dict[tuple, set] = defaultdict(set)
    for ref, vec in on_vecs:
        st = ref["state"]
        if st.get("temperature") is not None:
            by_family[(st.get("mode"), st.get("fan"), st.get("swing"))].add(vec)
    temp_active_families = {fam for fam, vecs in by_family.items() if len(vecs) >= 2}
    temp_active_modes = frozenset(fam[0] for fam in temp_active_families)

    distinct_temps = {
        ref["state"]["temperature"]
        for ref, _ in on_vecs
        if ref["state"].get("temperature") is not None
    }
    half_degree = any(isinstance(t, (int, float)) and float(t) % 1 != 0 for t in distinct_temps)

    if not temp_active_families and len(distinct_temps) >= 2:
        temp_info = ("unfactored", None, (), {})
    else:
        temp_filter = lambda s: (s.get("mode"), s.get("fan"), s.get("swing")) in temp_active_families
        temp_info = _discover_field(on_vecs, var_indices, "temperature", temp_filter)
        if temp_info[0] == "unfactored" and len(on_vecs) >= 8:
            temp_retry = _discover_field(
                on_vecs, var_indices, "temperature", temp_filter, min_purity=0.85, max_bits=6
            )
            if temp_retry[0] == "factored":
                temp_info = temp_retry

    mode_info = _discover_field(on_vecs, var_indices, "mode")
    if mode_info[0] == "unfactored" and len(on_vecs) >= 8:
        mode_retry = _discover_field(on_vecs, var_indices, "mode", min_purity=0.85, max_bits=4)
        if mode_retry[0] == "factored":
            mode_info = mode_retry

    fan_info = _discover_field(on_vecs, var_indices, "fan")
    if fan_info[0] == "unfactored" and temp_active_modes:
        fan_sub = _discover_field(on_vecs, var_indices, "fan", lambda s: s.get("mode") in temp_active_modes)
        if fan_sub[0] == "factored":
            fan_info = fan_sub
    if fan_info[0] == "unfactored" and len(on_vecs) >= 8:
        fan_retry = _discover_field(on_vecs, var_indices, "fan", min_purity=0.85, max_bits=4)
        if fan_retry[0] == "factored":
            fan_info = fan_retry

    swing_info = _discover_field(on_vecs, var_indices, "swing")

    vec_to_states: dict[tuple[int, ...], list[dict]] = defaultdict(list)
    for ref, vec in on_vecs:
        st = ref["state"]
        vec_to_states[vec].append({
            "power": "on",
            "mode": st.get("mode"),
            "fan": st.get("fan"),
            "swing": st.get("swing"),
            "temperature": st.get("temperature"),
        })
    exact_table = {}
    for vec, sts in vec_to_states.items():
        merged = {
            f: sts[0][f] if len({s[f] for s in sts}) == 1 else None
            for f in ("power", "mode", "fan", "swing", "temperature")
        }
        if merged["power"] == "on" and merged["mode"] is not None:
            exact_table[vec] = merged

    same_len_off = None
    off_prefix_diffs: tuple[tuple[int, int, float], ...] = ()
    for _, off_core in off_refs:
        candidate_off = None
        if len(off_core) == dom_len:
            candidate_off = off_core
        elif subframe_stride and len(off_core) > dom_len and (len(off_core) - dom_len) % subframe_stride == 0:
            candidate_off = off_core[:subframe_stride] + off_core[len(off_core) - (dom_len - subframe_stride):]
        if candidate_off is not None:
            off_var = extract_var_bits(candidate_off)
            off_const = tuple(1 if candidate_off[idx] > thr else 0 for idx, _, thr in const_bits)
            power_diffs = [
                (const_bits[pos][0], off_const[pos], const_bits[pos][2])
                for pos in range(len(const_bits))
                if off_const[pos] != const_bits[pos][1]
            ]
            for k in range(len(var_indices)):
                on_set = {vec[k] for _, vec in on_vecs}
                if off_var[k] not in on_set:
                    power_diffs.append((var_indices[k], off_var[k], var_thresholds[k]))
            off_mode_key = None
            if not power_diffs and mode_info[0] == "factored":
                cand_mkey = tuple(off_var[k] for k in mode_info[2])
                if cand_mkey not in mode_info[3]:
                    off_mode_key = (mode_info[2], cand_mkey)
            same_len_off = {"power_diffs": tuple(power_diffs), "off_var": off_var, "off_mode_key": off_mode_key}
            break
    if subframe_stride:
        prefix_diffs = []
        for _, off_core in off_refs:
            if len(off_core) > dom_len and (len(off_core) - dom_len) % subframe_stride == 0:
                prefix_diffs = [
                    (idx, 1 if off_core[idx] > thr else 0, thr)
                    for idx, exp, thr in const_bits
                    if idx < subframe_stride and (1 if off_core[idx] > thr else 0) != exp
                ]
                break
        off_prefix_diffs = tuple(prefix_diffs)

    factored_ready = (
        len(dom_on) >= 4
        and temp_info[0] in ("factored", "constant")
        and mode_info[0] in ("factored", "constant")
    )
    return {
        "dom_len": dom_len,
        "n_samples": len(dom_on),
        "struct_pulses": tuple(struct_pulses),
        "subframe_stride": subframe_stride,
        "const_bits": tuple(const_bits),
        "var_indices": tuple(var_indices),
        "var_thresholds": var_thresholds,
        "temp": temp_info,
        "mode": mode_info,
        "fan": fan_info,
        "swing": swing_info,
        "temp_active_modes": temp_active_modes,
        "half_degree": half_degree,
        "factored_ready": factored_ready,
        "exact_table": exact_table,
        "same_len_off": same_len_off,
        "off_prefix_diffs": off_prefix_diffs,
    }


def compile_auto_decoder(candidate_references: list[dict]) -> dict | None:
    """Synthesize a bit-level protocol decoder from any codebook's candidate references."""
    on_by_len: dict[int, list[tuple[dict, list[int]]]] = defaultdict(list)
    off_refs: list[tuple[dict, list[int]]] = []
    for ref in candidate_references:
        core = _strip_wakeup_preamble(ref["timings_us"])
        state = ref.get("state") or {}
        if state.get("power") == "off":
            off_refs.append((ref, core))
        elif state.get("power") == "on" and ref.get("applyable"):
            on_by_len[len(core)].append((ref, core))

    total_on = sum(len(v) for v in on_by_len.values())
    if total_on < 2:
        return None

    models_by_len = {}
    for length, items in sorted(on_by_len.items(), key=lambda kv: -len(kv[1])):
        if len(items) >= 2 and len(items) / total_on >= 0.15:
            model = _compile_length_model(items, off_refs)
            if model is not None:
                models_by_len[length] = model
    if not models_by_len:
        return None

    diff_len_offs = [(len(core), core) for _, core in off_refs if len(core) not in models_by_len]
    primary = next(iter(models_by_len.values()))
    summary = {
        "lengths": sorted(models_by_len),
        "factored": any(m["factored_ready"] for m in models_by_len.values()),
        "half_degree": any(m["half_degree"] for m in models_by_len.values()),
        "fields": {
            "temperature": primary["temp"][0],
            "mode": primary["mode"][0],
            "fan": primary["fan"][0],
            "swing": primary["swing"][0],
        },
        "const_bits": len(primary["const_bits"]),
        "var_bits": len(primary["var_indices"]),
    }
    return {
        "models_by_len": models_by_len,
        "diff_len_offs": diff_len_offs,
        "summary": summary,
    }


def _decode_against_model(m: dict, seq: list[int]) -> tuple[dict, str] | None:
    for idx, med in m["struct_pulses"]:
        a = seq[idx]
        if abs(a - med) > max(200.0, 0.25 * min(a, med)):
            return None

    same_off = m["same_len_off"]
    power_idx_set = {idx for idx, _, _ in same_off["power_diffs"]} if same_off else set()
    non_power_const = [(idx, exp, thr) for idx, exp, thr in m["const_bits"] if idx not in power_idx_set]
    n_const = len(non_power_const)
    const_fails = prefix_fails = 0
    prefix_len = min(12, n_const)
    for pos, (idx, exp, thr) in enumerate(non_power_const):
        if (1 if seq[idx] > thr else 0) != exp:
            const_fails += 1
            if pos < prefix_len:
                prefix_fails += 1
    max_const_fails = 0 if n_const < 12 else max(2, int(n_const * 0.08))
    max_prefix_fails = 0 if prefix_len < 8 else 1
    if const_fails > max_const_fails or prefix_fails > max_prefix_fails:
        return None

    var_bits = tuple(1 if seq[idx] > thr else 0 for idx, thr in zip(m["var_indices"], m["var_thresholds"]))

    if same_off is not None:
        if same_off["power_diffs"]:
            if all((1 if seq[idx] > thr else 0) == exp for idx, exp, thr in same_off["power_diffs"]):
                return {"power": "off", "mode": None, "fan": None, "temperature": None}, "auto_off"
        elif same_off.get("off_mode_key") is not None:
            mbidxs, mkey = same_off["off_mode_key"]
            if tuple(var_bits[k] for k in mbidxs) == mkey:
                return {"power": "off", "mode": None, "fan": None, "temperature": None}, "auto_off"
        elif var_bits == same_off["off_var"]:
            return {"power": "off", "mode": None, "fan": None, "temperature": None}, "auto_off"

    if m["factored_ready"]:
        def eval_field(finfo):
            kind, meta, bidxs, table = finfo
            if kind == "constant":
                return meta, True
            if kind == "factored":
                key = tuple(var_bits[k] for k in bidxs)
                if key in table:
                    return table[key], True
                return None, False
            return None, False

        mode, mode_ok = eval_field(m["mode"])
        if mode_ok and mode is not None:
            if mode not in m["temp_active_modes"] or mode == "fan_only":
                temp, temp_ok = None, True
            else:
                temp, temp_ok = eval_field(m["temp"])
            if temp_ok and (n_const >= 10 or var_bits in m["exact_table"]):
                fan, fan_ok = eval_field(m["fan"])
                swing, swing_ok = eval_field(m["swing"])
                state = {"power": "on", "mode": mode, "fan": fan if fan_ok else None, "temperature": temp}
                if swing_ok and swing is not None:
                    state["swing"] = swing
                return state, "auto_factored"

    if var_bits in m["exact_table"]:
        return dict(m["exact_table"][var_bits]), "auto_exact_bits"
    if len(var_bits) >= 12:
        best_d, second_d, best_st = 999, 999, None
        for ref_vec, st in m["exact_table"].items():
            d = sum(a != b for a, b in zip(var_bits, ref_vec))
            if d < best_d:
                second_d = best_d
                best_d, best_st = d, st
            elif d < second_d:
                second_d = d
        if best_d <= 1 and second_d - best_d >= 2:
            return dict(best_st), "auto_hamming"
    return None


def _align_state_to_profile(state: dict, profile: dict) -> dict | None:
    if state.get("power") == "off":
        return {"power": "off", "mode": None, "fan": None, "temperature": None}

    data = profile.get("data", {})
    raw_modes = [m for m in data.get("operationModes", ()) if m in _HA_MODES]
    if profile.get("legacy"):
        supported_modes = {ref["state"].get("mode") for ref in profile.get("candidate_references", ())}
        valid_modes = [m for m in raw_modes if m in supported_modes]
    else:
        valid_modes = raw_modes

    raw_mode = state.get("mode")
    if raw_mode in valid_modes:
        mode = raw_mode
    elif raw_mode == "auto" and "heat_cool" in valid_modes:
        mode = "heat_cool"
    elif raw_mode == "heat_cool" and "auto" in valid_modes:
        mode = "auto"
    else:
        return None

    raw_temp = state.get("temperature")
    low = float(data.get("minTemperature", 16.0))
    high = float(data.get("maxTemperature", 30.0))
    if mode == "fan_only" or raw_temp is None or not (min(10.0, low - 2.0) <= raw_temp <= max(40.0, high + 2.0)):
        temp = None
    else:
        temp = min(high, max(low, float(raw_temp)))

    commands_mode = data.get("commands", {}).get(mode, {})
    if profile.get("legacy"):
        usable_set = {
            ref["state"].get("fan")
            for ref in profile.get("candidate_references", ())
            if ref["state"].get("mode") == mode
        }
        usable_fans = [f for f in commands_mode if f in usable_set]
    else:
        usable_fans = list(commands_mode)
    raw_fan = state.get("fan")
    fan = raw_fan if raw_fan in usable_fans else (usable_fans[0] if len(usable_fans) == 1 else None)

    aligned = {"power": "on", "mode": mode, "fan": fan, "temperature": temp}
    raw_swing = state.get("swing")
    if raw_swing is not None and fan is not None:
        branch = commands_mode.get(fan, {})
        if isinstance(branch, dict) and raw_swing in branch and isinstance(branch[raw_swing], dict):
            aligned["swing"] = raw_swing
    return aligned


def _match_diff_len_off(core: list[int], off_ref: list[int]) -> bool:
    """Match a different-length OFF frame strictly first, then by header/prefix/mark consistency."""
    off_len = len(off_ref)
    if len(core) != off_len or off_len < 3:
        return False
    strict_fails = sum(1 for a, b in zip(core, off_ref) if abs(a - b) > 120.0 + 0.20 * min(a, b))
    if strict_fails <= max(1, min(3, off_len // 120)):
        return True
    if off_len < 50:
        return False
    # Header + leading vendor prefix must match, marks stay consistent, and only bounded state spaces may flip.
    if (abs(core[0] - off_ref[0]) > max(200.0, 0.25 * min(core[0], off_ref[0]))
            or abs(core[1] - off_ref[1]) > max(200.0, 0.25 * min(core[1], off_ref[1]))):
        return False
    pfx_end = min(34, off_len)
    pfx_fails = sum(
        1 for i in range(2, pfx_end)
        if abs(core[i] - off_ref[i]) > 120.0 + 0.20 * min(core[i], off_ref[i])
    )
    if pfx_fails > 1:
        return False
    mark_fails = sum(
        1 for i in range(2, off_len, 2)
        if abs(core[i] - off_ref[i]) > 120.0 + 0.20 * min(core[i], off_ref[i])
    )
    if mark_fails > max(1, off_len // 80):
        return False
    data_spaces = off_ref[3::2]
    lo_sp = min(data_spaces) * 0.70 - 120.0
    hi_sp = max(data_spaces) * 1.30 + 120.0
    space_fails = 0
    for i in range(3, off_len, 2):
        a, b = core[i], off_ref[i]
        if abs(a - b) > 120.0 + 0.20 * min(a, b):
            if not (lo_sp <= a <= hi_sp):
                return False
            space_fails += 1
    return space_fails <= max(4, int((off_len // 2) * 0.20))


def decode_auto_protocol(timings: list, auto_decoder: dict, profile: dict | None = None) -> dict | None:
    """Decode timings using an auto-synthesized decoder and align to profile when provided."""
    if not isinstance(auto_decoder, dict):
        return None
    unsigned = _normalize_timings(timings)
    if unsigned is None:
        return None
    core = _strip_wakeup_preamble(unsigned)
    n = len(core)

    decoded = None
    m = auto_decoder.get("models_by_len", {}).get(n)
    if m is not None:
        decoded = _decode_against_model(m, core)

    if decoded is None:
        for model in auto_decoder.get("models_by_len", {}).values():
            stride = model.get("subframe_stride")
            dom_len = model["dom_len"]
            if not stride or n <= dom_len or (n - dom_len) % stride != 0:
                continue
            m0, m1 = model["struct_pulses"][0][1], model["struct_pulses"][1][1]
            tail_start = n - (dom_len - stride)
            if not all(
                abs(core[pos] - m0) <= max(200.0, 0.25 * min(core[pos], m0))
                and abs(core[pos + 1] - m1) <= max(200.0, 0.25 * min(core[pos + 1], m1))
                for pos in range(0, tail_start + 1, stride)
            ):
                continue
            off_pdiffs = model.get("off_prefix_diffs")
            if off_pdiffs and all((1 if core[idx] > thr else 0) == exp for idx, exp, thr in off_pdiffs):
                decoded = ({"power": "off", "mode": None, "fan": None, "temperature": None}, "auto_off")
                break
            collapsed = core[:stride] + core[tail_start:]
            cand = _decode_against_model(model, collapsed)
            if cand is not None:
                decoded = cand
                break

    if decoded is None:
        for off_len, off_ref in auto_decoder.get("diff_len_offs", ()):
            if n == off_len and _match_diff_len_off(core, off_ref):
                decoded = ({"power": "off", "mode": None, "fan": None, "temperature": None}, "auto_off")
                break

    if decoded is None:
        return None

    raw_state, mode_tag = decoded
    state = _align_state_to_profile(raw_state, profile) if profile is not None else raw_state
    if state is None:
        return None

    brand = (profile.get("data", {}).get("manufacturer") if profile else None) or "Auto"
    return {
        "state": state,
        "protocol": "Auto-Inferred",
        "brand": brand,
        "raw_temperature": raw_state.get("temperature"),
        "raw_fan": raw_state.get("fan"),
        "swing_v": raw_state.get("swing"),
        "decode_mode": mode_tag,
    }
