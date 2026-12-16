"""Bit-level AC IR protocol decoders and SmartIR profile state mapping."""

from __future__ import annotations

import math

_HA_MODES = frozenset({"cool", "heat", "auto", "heat_cool", "dry", "fan_only"})
HALF_DEGREE_PROTOCOLS = frozenset({"Panasonic-Kaseikyo-27B", "Daikin-19B"})

_MIDEA_GRAY_TEMP = {
    0: 17.0, 1: 18.0, 3: 19.0, 2: 20.0, 6: 21.0, 7: 22.0, 5: 23.0,
    4: 24.0, 12: 25.0, 13: 26.0, 9: 27.0, 8: 28.0, 10: 29.0, 11: 30.0,
}

_FAN_ALIASES = {
    "auto": ("auto",),
    "quiet": ("quiet", "silent", "low", "lowest"),
    "silent": ("silent", "quiet", "low", "lowest"),
    "low (1)": ("low", "level1", "lowest", "1", "quiet"),
    "low": ("low", "level1", "lowest", "1", "quiet"),
    "med-low (2)": ("lowmedium", "mediumlow", "level2", "2", "mid", "medium", "med", "low"),
    "mid (3)": ("mid", "medium", "med", "middle", "level3", "3"),
    "mid": ("mid", "medium", "med", "middle", "level3", "3"),
    "med-high (4)": ("mediumhigh", "highmedium", "level4", "4", "high", "mid", "medium"),
    "high (5)": ("high", "level5", "highest", "5", "max", "maximum", "top"),
    "high": ("high", "level5", "highest", "5", "max", "maximum", "top"),
    "turbo": ("turbo", "powerful", "highest", "high", "maximum", "top"),
    "econo": ("econo", "eco", "quiet", "low", "auto"),
}


def normalize_timings(timings: list) -> list[int] | None:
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


def _split_subframes(timings_us: list[int], gap_us: int = 7000) -> list[list[int]]:
    """Split IR timing list into sub-frames at long space gaps."""
    frames, cur = [], []
    for idx, dur in enumerate(timings_us):
        if idx % 2 == 1 and dur >= gap_us:
            if cur:
                frames.append(cur)
                cur = []
        else:
            cur.append(dur)
    if cur:
        frames.append(cur)
    return frames


def _decode_bytes(
    sf: list[int],
    *,
    lsb: bool = True,
    hdr_min: int = 2000,
    space_thresh: int = 850,
) -> list[int]:
    """Extract byte list from mark/space sub-frame using pulse-distance encoding."""
    start = 2 if len(sf) >= 4 and sf[0] >= hdr_min else 0
    bits = [1 if sf[i] > space_thresh else 0 for i in range(start + 1, len(sf), 2)]
    out = []
    for offset in range(0, len(bits) - 7, 8):
        if lsb:
            val = sum(bits[offset + k] << k for k in range(8))
        else:
            val = sum(bits[offset + k] << (7 - k) for k in range(8))
        out.append(val)
    return out


def _decode_msb_int(sf: list[int], *, hdr_min: int = 2000, space_thresh: int = 1000) -> tuple[int, int]:
    """Extract MSB-first integer and bit count from a single sub-frame."""
    start = 2 if len(sf) >= 4 and sf[0] >= hdr_min else 0
    val, count = 0, 0
    for i in range(start + 1, len(sf), 2):
        val = (val << 1) | (1 if sf[i] > space_thresh else 0)
        count += 1
    return val, count


def _decode_panasonic(sfs: list[list[int]]) -> dict | None:
    if len(sfs) not in (1, 2):
        return None
    if len(sfs) == 2:
        b1 = _decode_bytes(sfs[0], lsb=True)
        if len(b1) != 8 or b1[:4] != [0x02, 0x20, 0xE0, 0x04]:
            return None
    b2 = _decode_bytes(sfs[-1], lsb=True)
    if len(b2) != 19 or b2[:4] != [0x02, 0x20, 0xE0, 0x04]:
        return None
    checksum_ok = (sum(b2[:-1]) & 0xFF) == b2[-1]
    power = "ON" if (b2[5] & 0x01) else "OFF"
    mode = {0: "auto", 2: "dry", 3: "cool", 4: "heat", 6: "fan_only"}.get((b2[5] >> 4) & 0x07, "unknown")
    temp = (b2[6] & 0x3F) / 2.0
    fan = {0xA: "auto", 0x3: "low (1)", 0x4: "med-low (2)", 0x5: "mid (3)", 0x6: "med-high (4)", 0x7: "high (5)"}.get(
        (b2[8] >> 4) & 0x0F, f"0x{(b2[8] >> 4) & 0x0F:X}"
    )
    swing_v = "auto" if (b2[8] & 0x0F) == 0x0F else f"pos {b2[8] & 0x0F}"
    swing_h = "auto" if (b2[9] & 0x0F) == 0x0D else f"pos {b2[9] & 0x0F}" if (b2[9] & 0x0F) else None
    extra = {}
    if b2[13] == 0x01:
        extra["profile"] = "powerful"
    elif b2[13] == 0x20:
        extra["profile"] = "quiet"
    return {
        "brand": "Panasonic",
        "protocol": "Panasonic-Kaseikyo-27B",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": None if mode == "fan_only" else temp,
        "fan": fan,
        "swing_v": swing_v,
        "swing_h": swing_h,
        "extra": extra,
        "raw_hex": " ".join(f"{x:02X}" for x in b2),
    }


def _decode_mhi88(sfs: list[list[int]]) -> dict | None:
    if len(sfs) != 1:
        return None
    b = _decode_bytes(sfs[0], lsb=True)
    if len(b) != 11 or b[:4] != [0x52, 0xAE, 0xC3, 0x26]:
        return None
    checksum_ok = (b[5] ^ b[6] == 0xFF) and (b[7] ^ b[8] == 0xFF) and (b[9] ^ b[10] == 0xFF)
    v5, v7, v9 = b[5] ^ 0xFF, b[7] ^ 0xFF, b[9] ^ 0xFF
    power = "ON" if (v9 & 0x08) else "OFF"
    mode = {0: "auto", 1: "cool", 2: "dry", 3: "fan_only", 4: "heat"}.get(v9 & 0x07, "unknown")
    temp = float(17 + (v9 >> 4))
    fan = {0: "auto", 2: "low", 3: "mid", 4: "high", 6: "turbo", 7: "econo"}.get(
        (v7 >> 5) & 0x07, f"0x{(v7 >> 5) & 0x07:X}"
    )
    vane_bits = ((v5 & 0xE0) >> 5) | ((v7 & 0x1F) << 3)
    swing_v = f"vane 0x{vane_bits:02X}" if vane_bits else None
    return {
        "brand": "Mitsubishi Heavy",
        "protocol": "MitsubishiHeavy-88",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": None if mode == "fan_only" else temp,
        "fan": fan,
        "swing_v": swing_v,
        "swing_h": None,
        "extra": {},
        "raw_hex": " ".join(f"{x:02X}" for x in b),
    }


def _decode_daikin19(sfs: list[list[int]]) -> dict | None:
    b = _decode_bytes(sfs[-1], lsb=True)
    if len(b) != 19 or b[:4] != [0x11, 0xDA, 0x27, 0x00]:
        return None
    checksum_ok = (sum(b[:-1]) & 0xFF) == b[-1]
    power = "ON" if (b[5] & 0x01) else "OFF"
    mode = {0: "auto", 2: "dry", 3: "cool", 4: "heat", 6: "fan_only"}.get((b[5] >> 4) & 0x07, "unknown")
    temp = None if (mode == "fan_only" or (mode == "dry" and b[6] >= 0x80)) else b[6] / 2.0
    fan = {
        0xA: "auto", 0xB: "quiet", 0x3: "low (1)", 0x4: "med-low (2)",
        0x5: "mid (3)", 0x6: "med-high (4)", 0x7: "high (5)",
    }.get((b[8] >> 4) & 0x0F, f"0x{(b[8] >> 4) & 0x0F:X}")
    swing_v = "on" if (b[8] & 0x0F) == 0x0F else "off"
    swing_h = "on" if (b[9] & 0x0F) == 0x0F else "off"
    return {
        "brand": "Daikin",
        "protocol": "Daikin-19B",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": temp,
        "fan": fan,
        "swing_v": swing_v,
        "swing_h": swing_h,
        "extra": {},
        "raw_hex": " ".join(f"{x:02X}" for x in b),
    }


def _decode_mitsu_electric(sfs: list[list[int]]) -> dict | None:
    b = _decode_bytes(sfs[0], lsb=True)
    if len(b) != 18 or b[:4] != [0x23, 0xCB, 0x26, 0x01]:
        return None
    checksum_ok = (sum(b[:-1]) & 0xFF) == b[-1]
    power = "ON" if (b[5] & 0x20) else "OFF"
    mode = {0x08: "heat", 0x10: "dry", 0x18: "cool", 0x20: "auto", 0x38: "fan_only"}.get(b[6] & 0x38, "unknown")
    temp = float(16 + (b[7] & 0x0F))
    fan = {0: "auto", 1: "low (1)", 2: "med-low (2)", 3: "mid (3)", 4: "high (4)", 5: "silent"}.get(
        b[9] & 0x07, f"0x{b[9] & 0x07:X}"
    )
    swing_v = {0: "auto", 1: "highest", 2: "high", 3: "mid", 4: "low", 5: "lowest", 7: "swing"}.get(
        (b[9] >> 3) & 0x07, f"pos {(b[9] >> 3) & 0x07}"
    )
    return {
        "brand": "Mitsubishi Electric",
        "protocol": "MitsubishiElectric-144",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": None if mode == "fan_only" else temp,
        "fan": fan,
        "swing_v": swing_v,
        "swing_h": None,
        "extra": {},
        "raw_hex": " ".join(f"{x:02X}" for x in b),
    }


def _decode_lg28(unsigned: list[int]) -> dict | None:
    """Decode LG1 (~8.5/4.2ms) and LG2/Dual Inverter (~3.2/9.9ms) 28-bit AC frames."""
    n = len(unsigned)
    if n < 59:
        return None
    pos = 2 if (n >= 61 and unsigned[0] < 1200 and unsigned[1] >= 12000) else 0
    rem = unsigned[pos:]
    if len(rem) not in (59, 60):
        return None
    h0, h1 = rem[0], rem[1]
    is_lg1 = 6000 <= h0 <= 10500 and 2800 <= h1 <= 5800
    is_lg2 = 2200 <= h0 <= 4600 and 7800 <= h1 <= 11500
    if not (is_lg1 or is_lg2):
        return None
    val = 0
    for k in range(28):
        val = (val << 1) | (1 if rem[2 + 2 * k + 1] > 1000 else 0)
    if (val >> 20) != 0x88:
        return None
    checksum_ok = (sum((val >> shift) & 0xF for shift in (16, 12, 8, 4)) & 0xF) == (val & 0xF)
    if (val >> 4) == 0x88C005:
        power, mode, temp, fan = "OFF", "off", None, None
    elif ((val >> 16) & 0x0F) == 0x00:
        power = "ON"
        mode = {0: "cool", 1: "dry", 2: "fan_only", 3: "auto", 4: "heat", 6: "auto"}.get(
            (val >> 12) & 0x07, "unknown"
        )
        temp = None if mode == "fan_only" else float(15 + ((val >> 8) & 0x0F))
        fan_nibble = (val >> 4) & 0x0F
        fan = {
            0x0: "low",
            0x1: "med-low (2)",
            0x2: "mid",
            0x4: "high",
            0x5: "auto",
            0x9: "med-low (2)",
            0xA: "med-high (4)",
        }.get(fan_nibble, f"0x{fan_nibble:X}")
    else:
        return None
    return {
        "brand": "LG",
        "protocol": "LG-28",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": temp,
        "fan": fan,
        "swing_v": None,
        "swing_h": None,
        "extra": {"variant": "LG2" if is_lg2 else "LG1"},
        "raw_hex": f"0x{val:07X}",
    }


def _decode_gree64(sfs: list[list[int]]) -> dict | None:
    if len(sfs) not in (2, 4) or sfs[0][0] < 7000:
        return None
    b0 = _decode_bytes(sfs[0], lsb=True, hdr_min=7000, space_thresh=1000)
    b1 = _decode_bytes(sfs[1], lsb=True, hdr_min=7000, space_thresh=1000)
    if len(b0) != 4 or len(b1) != 4 or (b0[3] & 0xF0) != 0x50:
        return None
    checksum_ok = ((sum(x & 0xF for x in b0) + sum(x >> 4 for x in b1[:3]) + 10) & 0xF) == (b1[3] >> 4)
    power = "ON" if (b0[0] & 0x08) else "OFF"
    mode = {0: "auto", 1: "cool", 2: "dry", 3: "fan_only", 4: "heat"}.get(b0[0] & 0x07, "unknown")
    fan = {0: "auto", 1: "low", 2: "mid", 3: "high"}.get((b0[0] >> 4) & 0x03)
    temp = None if mode == "fan_only" else float(16 + (b0[1] & 0x0F))
    return {
        "brand": "Gree",
        "protocol": "Gree-64",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": temp,
        "fan": fan,
        "swing_v": None,
        "swing_h": None,
        "extra": {},
        "raw_hex": " ".join(f"{x:02X}" for x in b0 + b1),
    }


def _decode_midea48(sfs: list[list[int]]) -> dict | None:
    if not sfs or not 3500 <= sfs[0][0] <= 5500:
        return None
    b = _decode_bytes(sfs[0], lsb=False, hdr_min=3500, space_thresh=1000)
    if len(b) < 6 or b[0] != 0xB2:
        return None
    checksum_ok = (b[0] ^ b[1] == 0xFF) and (b[2] ^ b[3] == 0xFF) and (b[4] ^ b[5] == 0xFF)
    if b[2] == 0x7B and b[4] == 0xE0:
        power, mode, temp, fan = "OFF", "off", None, None
    else:
        power = "ON"
        mode = (
            "fan_only"
            if (b[4] >> 4) == 0xE
            else {0: "cool", 1: "dry", 2: "auto", 3: "heat"}.get((b[4] >> 2) & 0x03, "unknown")
        )
        temp = None if mode == "fan_only" else _MIDEA_GRAY_TEMP.get(b[4] >> 4)
        fan = {5: "auto", 4: "low", 2: "mid", 1: "high"}.get(b[2] >> 5, f"0x{b[2] >> 5:X}")
    return {
        "brand": "Midea",
        "protocol": "Midea-48",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": temp,
        "fan": fan,
        "swing_v": None,
        "swing_h": None,
        "extra": {},
        "raw_hex": " ".join(f"{x:02X}" for x in b[:6]),
    }


def _decode_toshiba72(sfs: list[list[int]]) -> dict | None:
    if not sfs or not 3500 <= sfs[0][0] <= 5500:
        return None
    b = _decode_bytes(sfs[0], lsb=False, hdr_min=3500, space_thresh=1000)
    if len(b) != 9 or b[0] != 0xF2 or b[1] != 0x0D:
        return None
    checksum_ok = (b[0] ^ b[1] == 0xFF) and (b[2] ^ b[3] == 0xFF) and ((b[4] ^ b[5] ^ b[6] ^ b[7]) == b[8])
    mode_n = b[6] & 0x07
    if mode_n == 7:
        power, mode, temp, fan = "OFF", "off", None, None
    else:
        power = "ON"
        mode = {0: "auto", 1: "cool", 2: "dry", 3: "heat", 4: "fan_only"}.get(mode_n, "unknown")
        temp = None if mode == "fan_only" else float(17 + (b[5] >> 4))
        fan = {
            0: "auto", 1: "quiet", 2: "low (1)", 3: "med-low (2)",
            4: "mid (3)", 5: "med-high (4)", 6: "high (5)",
        }.get((b[6] >> 5) & 0x07, f"0x{(b[6] >> 5) & 0x07:X}")
    return {
        "brand": "Toshiba",
        "protocol": "Toshiba-72",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": temp,
        "fan": fan,
        "swing_v": None,
        "swing_h": None,
        "extra": {},
        "raw_hex": " ".join(f"{x:02X}" for x in b),
    }


def _samsung_section_checksum_ok(sec: list[int]) -> bool:
    bit_count = (
        bin(sec[0]).count("1")
        + bin(sec[1] & 0x0F).count("1")
        + bin(sec[2] >> 4).count("1")
        + sum(bin(sec[idx]).count("1") for idx in range(3, 7))
    )
    actual = ((sec[2] & 0x0F) << 4) | (sec[1] >> 4)
    return actual == ((~bit_count) & 0xFF)


def _decode_samsung(unsigned: list[int]) -> dict | None:
    """Decode 2- or 3-section Samsung AC frames directly from unsigned timings."""
    n = len(unsigned)
    if n < 231:
        return None
    pos = 2 if (unsigned[0] < 1200 and unsigned[1] >= 12000) else 0
    sections = []
    while pos + 115 <= n and len(sections) < 3:
        if not (2000 <= unsigned[pos] <= 4000 and 7000 <= unsigned[pos + 1] <= 11000):
            return None
        bit_start = pos + 2
        bits = [1 if unsigned[bit_start + 2 * k + 1] > 1000 else 0 for k in range(56)]
        sections.append([sum(bits[off + b] << b for b in range(8)) for off in range(0, 56, 8)])
        pos += 115
        if pos < n:
            if pos == n - 1:
                pos = n
                break
            if not (1500 <= unsigned[pos] <= 10000):
                return None
            pos += 1
    if len(sections) not in (2, 3) or pos != n:
        return None
    s0, sl = sections[0], sections[-1]
    if s0[0] != 0x02 or sl[0] != 0x01 or (s0[1] & 0x0F) != 0x02 or (sl[1] & 0x0F) != 0x02:
        return None
    if len(sections) == 3 and (sections[1][0] != 0x01 or (sections[1][1] & 0x0F) != 0x02):
        return None

    checksum_ok = all(_samsung_section_checksum_ok(sec) for sec in sections)
    power_on = ((s0[6] & 0x30) == 0x30) and ((sl[6] & 0x30) == 0x30)
    if not power_on:
        power, mode, temp, fan, swing_v = "OFF", "off", None, None, None
    else:
        power = "ON"
        mode = {0: "auto", 1: "cool", 2: "dry", 3: "fan_only", 4: "heat"}.get((sl[5] >> 4) & 0x07, "unknown")
        temp = None if mode == "fan_only" else float(16 + ((sl[4] >> 4) & 0x0F))
        fan_bits = (sl[5] >> 1) & 0x07
        if fan_bits == 0 and s0[5] == 0x20:
            fan = "quiet"
        else:
            fan = {0: "auto", 2: "low", 4: "mid", 5: "high", 6: "auto", 7: "turbo"}.get(fan_bits, f"0x{fan_bits:X}")
        swing_v = {0xA: "vertical", 0xB: "horizontal", 0xC: "both", 0xF: "off"}.get(sl[2] >> 4, f"0x{sl[2] >> 4:X}")

    return {
        "brand": "Samsung",
        "protocol": "Samsung-AC",
        "checksum_ok": checksum_ok,
        "power": power,
        "mode": mode,
        "temperature": temp,
        "fan": fan,
        "swing_v": swing_v,
        "swing_h": None,
        "extra": {"sections": len(sections)},
        "raw_hex": " | ".join(" ".join(f"{x:02X}" for x in sec) for sec in sections),
    }


DECODERS = (
    _decode_panasonic,
    _decode_mhi88,
    _decode_daikin19,
    _decode_mitsu_electric,
    _decode_gree64,
    _decode_midea48,
    _decode_toshiba72,
)

RAW_DECODERS = (_decode_lg28, _decode_samsung)


def decode_ac_ir(timings: list) -> dict | None:
    """Decode signed or unsigned AC IR timings into a structured state dictionary."""
    unsigned = normalize_timings(timings)
    if unsigned is None:
        return None
    sfs = _split_subframes(unsigned)
    for decoder in DECODERS:
        decoded = decoder(sfs)
        if decoded is not None:
            decoded["pulses"] = len(unsigned)
            return decoded
    for raw_decoder in RAW_DECODERS:
        decoded = raw_decoder(unsigned)
        if decoded is not None:
            decoded["pulses"] = len(unsigned)
            return decoded
    return None


def infer_profile_protocols(candidate_references: list[dict], max_samples: int = 16) -> frozenset[str]:
    """Identify which bit-level AC protocol(s) a compiled codebook implements."""
    n = len(candidate_references)
    if not n:
        return frozenset()
    if n <= max_samples:
        indices = range(n)
    else:
        indices = [round(i * (n - 1) / (max_samples - 1)) for i in range(max_samples)]
    protocols = set()
    for idx in indices:
        decoded = decode_ac_ir(candidate_references[idx]["timings_us"])
        if decoded and decoded.get("checksum_ok"):
            protocols.add(decoded["protocol"])
    return frozenset(protocols)


def _map_fan(raw_fan: str | None, usable_fans: list[str]) -> str | None:
    if not raw_fan or not usable_fans:
        return None
    by_lower = {fan.lower(): fan for fan in usable_fans}
    key = raw_fan.lower()
    if key in by_lower:
        return by_lower[key]
    for alias in _FAN_ALIASES.get(key, ()):
        if alias in by_lower:
            return by_lower[alias]
    return None


def map_decoded_to_profile_state(decoded: dict, profile: dict) -> dict | None:
    """Validate and map a checksum-verified protocol frame to a profile's HA state."""
    if not isinstance(decoded, dict) or not decoded.get("checksum_ok"):
        return None
    if decoded.get("protocol") not in profile.get("protocols", ()):
        return None
    if decoded.get("power") == "OFF":
        return {"power": "off", "mode": None, "fan": None, "temperature": None}

    data = profile.get("data", {})
    raw_modes = [m for m in data.get("operationModes", ()) if m in _HA_MODES]
    if profile.get("legacy"):
        cand_refs = profile.get("candidate_references", ())
        supported_modes = {ref["state"].get("mode") for ref in cand_refs}
        valid_modes = [m for m in raw_modes if m in supported_modes]
    else:
        valid_modes = raw_modes

    raw_mode = decoded.get("mode")
    if raw_mode in valid_modes:
        mode = raw_mode
    elif raw_mode == "auto" and "heat_cool" in valid_modes:
        mode = "heat_cool"
    elif raw_mode == "heat_cool" and "auto" in valid_modes:
        mode = "auto"
    else:
        return None

    raw_temp = decoded.get("temperature")
    if mode == "fan_only" or raw_temp is None or not 10.0 <= raw_temp <= 40.0:
        temp = None
    else:
        low = float(data.get("minTemperature", 16.0))
        high = float(data.get("maxTemperature", 30.0))
        step = (
            0.5
            if (data.get("precision", 1.0) == 0.5 or decoded.get("protocol") in HALF_DEGREE_PROTOCOLS)
            else 1.0
        )
        aligned = round(raw_temp * 2.0) / 2.0 if step == 0.5 else float(int(raw_temp + 0.5))
        temp = min(high, max(low, aligned))

    commands_mode = data.get("commands", {}).get(mode, {})
    if profile.get("legacy"):
        usable_set = {
            ref["state"].get("fan")
            for ref in profile.get("candidate_references", ())
            if ref["state"].get("mode") == mode
        }
        usable_fans = [fan for fan in commands_mode if fan in usable_set]
    else:
        usable_fans = list(commands_mode)
    fan = _map_fan(decoded.get("fan"), usable_fans)
    if fan is None and len(usable_fans) == 1:
        fan = usable_fans[0]

    return {"power": "on", "mode": mode, "fan": fan, "temperature": temp}


def decode_profile_protocol(timings_us: list, profile: dict) -> dict | None:
    """Decode timings and map to the profile state via hardcoded or auto-inferred protocol."""
    if profile.get("protocols"):
        decoded = decode_ac_ir(timings_us)
        if decoded is not None:
            state = map_decoded_to_profile_state(decoded, profile)
            if state is not None:
                return {
                    "state": state,
                    "protocol": decoded["protocol"],
                    "brand": decoded["brand"],
                    "raw_temperature": decoded["temperature"],
                    "raw_fan": decoded["fan"],
                    "swing_v": decoded["swing_v"],
                }
    auto_decoder = profile.get("auto_decoder")
    if auto_decoder is not None:
        from .ir_auto_decoder import decode_auto_protocol
        return decode_auto_protocol(timings_us, auto_decoder, profile)
    return None
