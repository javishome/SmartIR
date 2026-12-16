#!/usr/bin/env python3
"""Offline diagnostic tool to inspect SmartIR protocol & Auto-Inferred decoder quality."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import shutil
import sys
import tempfile
import types

ROOT = Path(__file__).resolve().parents[1]


def _load_smartir_modules():
    """Load SmartIR IR modules without requiring Home Assistant runtime dependencies."""
    if "custom_components.smartir.ir_profile" not in sys.modules:
        pkg_root = types.ModuleType("custom_components")
        pkg_root.__path__ = [str(ROOT / "custom_components")]
        pkg_smartir = types.ModuleType("custom_components.smartir")
        pkg_smartir.__path__ = [str(ROOT / "custom_components" / "smartir")]
        sys.modules.setdefault("custom_components", pkg_root)
        sys.modules["custom_components.smartir"] = pkg_smartir
    from custom_components.smartir import codes_loader, ir_auto_decoder, ir_decoder, ir_profile
    return codes_loader, ir_profile, ir_decoder, ir_auto_decoder


def _off_strategy(auto_decoder: dict | None) -> str:
    if not auto_decoder:
        return "none"
    for model in auto_decoder["models_by_len"].values():
        same_off = model.get("same_len_off")
        if same_off:
            if same_off.get("power_diffs"):
                return f"same_len_power_bits({len(same_off['power_diffs'])})"
            if same_off.get("off_mode_key"):
                return "same_len_mode_key"
            return "same_len_exact"
        if model.get("off_prefix_diffs"):
            return f"subframe_prefix_bits({len(model['off_prefix_diffs'])})"
    if auto_decoder.get("diff_len_offs"):
        lens = sorted({length for length, _ in auto_decoder["diff_len_offs"]})
        return f"diff_len({lens})"
    return "missing"


def diagnose_codebook(
    *,
    file_path: Path | None = None,
    device_code: int | None = None,
    jitter_us: int = 50,
    seed: int = 2026,
) -> dict:
    """Compile a SmartIR climate codebook and report protocol & auto-decoder quality."""
    if (file_path is None) == (device_code is None):
        raise ValueError("Provide exactly one of file_path or device_code")

    codes_loader, ir_profile, ir_decoder, ir_auto_decoder = _load_smartir_modules()

    tmp_dir: Path | None = None
    orig_custom_dir = codes_loader.CUSTOM_CODES_DIR
    try:
        if file_path is not None:
            path = Path(file_path)
            if not path.is_file():
                raise FileNotFoundError(f"Codebook file not found: {path}")
            tmp_dir = Path(tempfile.mkdtemp(prefix="smartir-diag-"))
            (tmp_dir / "climate").mkdir(parents=True)
            code = int(path.stem) if path.stem.isdigit() and int(path.stem) > 0 else 999999
            shutil.copyfile(path, tmp_dir / "climate" / f"{code}.json")
            codes_loader.CUSTOM_CODES_DIR = tmp_dir
        else:
            code = int(device_code)

        compiled = ir_profile.compile_broadlink_codebook(code)
    finally:
        codes_loader.CUSTOM_CODES_DIR = orig_custom_dir
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    source = compiled["source"]
    refs = compiled["candidate_references"]
    protocols = sorted(ir_decoder.infer_profile_protocols(refs))
    auto_dec = ir_auto_decoder.compile_auto_decoder(refs)

    prof_hardcoded = {
        "data": source,
        "candidate_references": refs,
        "legacy": True,
        "protocols": frozenset(protocols),
        "auto_decoder": None,
    }
    prof_auto = {
        "data": source,
        "candidate_references": refs,
        "legacy": True,
        "protocols": frozenset(),
        "auto_decoder": auto_dec,
    }

    def eval_roundtrip(profile: dict, *, use_auto: bool) -> dict:
        if use_auto and profile["auto_decoder"] is None:
            return {"tested": 0, "passed": 0, "missed": 0, "wrong": 0, "accuracy": 0.0, "samples": []}
        if not use_auto and not profile["protocols"]:
            return {"tested": 0, "passed": 0, "missed": 0, "wrong": 0, "accuracy": 0.0, "samples": []}
        tested = passed = missed = wrong = 0
        failures = []
        for idx, ref in enumerate(refs):
            exp = ref["state"]
            if exp["power"] == "on" and not ref.get("applyable"):
                continue
            tested += 1
            rng = random.Random(seed + idx)
            noisy = [
                min(65535, max(80, t + (rng.randint(-jitter_us, jitter_us) if jitter_us > 0 else 0)))
                for t in ref["timings_us"]
            ]
            res = (
                ir_auto_decoder.decode_auto_protocol(noisy, profile["auto_decoder"], profile)
                if use_auto
                else ir_decoder.decode_profile_protocol(noisy, profile)
            )
            if res is None:
                missed += 1
                if len(failures) < 5:
                    failures.append({"ref": ref["number"], "issue": "missed", "expected": exp})
                continue
            got = res["state"]
            ok = got.get("power") == exp.get("power")
            if ok and exp.get("power") == "on":
                ok = got.get("mode") == exp.get("mode")
                if ok and exp.get("temperature") is not None:
                    low = float(source.get("minTemperature", 16.0))
                    high = float(source.get("maxTemperature", 30.0))
                    clamped_exp = min(high, max(low, float(exp["temperature"])))
                    ok = got.get("temperature") == clamped_exp
            if ok:
                passed += 1
            else:
                wrong += 1
                if len(failures) < 5:
                    failures.append({"ref": ref["number"], "issue": "mismatch", "expected": exp, "got": got})
        return {
            "tested": tested,
            "passed": passed,
            "missed": missed,
            "wrong": wrong,
            "accuracy": round(passed / tested, 4) if tested else 0.0,
            "failures": failures,
        }

    hardcoded_eval = eval_roundtrip(prof_hardcoded, use_auto=False)
    auto_eval = eval_roundtrip(prof_auto, use_auto=True)
    active_mode = "hardcoded" if protocols else ("auto_inferred" if auto_dec else "none")

    warnings = []
    if compiled["invalid"]:
        warnings.append(f"{len(compiled['invalid'])} invalid Broadlink command(s) skipped")
    if not any(r["state"].get("power") == "off" for r in refs):
        warnings.append("No OFF command found in codebook")
    if auto_dec is None and not protocols:
        warnings.append("Auto-decoder could not compile (too few valid ON references or non-binary timings)")
    elif auto_dec is not None and not auto_dec["summary"]["factored"]:
        warnings.append("Auto-decoder fell back to exact-bit/Hamming table (one or more fields unfactored)")
    modes_fans = {}
    commands = source.get("commands") or {}
    for mode in source.get("operationModes") or ():
        branch = commands.get(mode)
        if isinstance(branch, dict):
            modes_fans[mode] = sorted(branch.keys())
            if len(branch) == 1:
                warnings.append(f"Mode '{mode}' only defines fan {list(branch.keys())}")

    return {
        "source": str(file_path) if file_path is not None else f"code:{device_code}",
        "manufacturer": source.get("manufacturer"),
        "models": source.get("supportedModels", []),
        "precision": source.get("precision"),
        "temperature_range": [source.get("minTemperature"), source.get("maxTemperature")],
        "modes_fans": modes_fans,
        "references": len(refs),
        "invalid_commands": len(compiled["invalid"]),
        "conflicts": len(compiled["conflicts"]),
        "active_decoder": active_mode,
        "hardcoded_protocols": protocols,
        "hardcoded_roundtrip": hardcoded_eval if protocols else None,
        "auto_decoder_summary": auto_dec["summary"] if auto_dec else None,
        "auto_off_strategy": _off_strategy(auto_dec),
        "auto_roundtrip": auto_eval,
        "jitter_us": jitter_us,
        "warnings": warnings,
    }


def _format_report(report: dict) -> str:
    lines = [
        f"Source: {report['source']}",
        f"Brand / Models: {report['manufacturer']} / {', '.join(report['models']) or '-'}",
        f"Range / Precision: {report['temperature_range'][0]}..{report['temperature_range'][1]} (step {report['precision']})",
        f"References: {report['references']} unique (invalid={report['invalid_commands']}, conflicts={report['conflicts']})",
        f"Active runtime decoder: {report['active_decoder']}"
        + (f" ({', '.join(report['hardcoded_protocols'])})" if report["hardcoded_protocols"] else ""),
    ]
    if report["hardcoded_roundtrip"]:
        ev = report["hardcoded_roundtrip"]
        lines.append(
            f"Hardcoded roundtrip (±{report['jitter_us']}us): {ev['passed']}/{ev['tested']} "
            f"({ev['accuracy'] * 100:.1f}%, missed={ev['missed']}, wrong={ev['wrong']})"
        )
    summary = report["auto_decoder_summary"]
    if summary:
        lines.append(
            f"Auto-Inferred summary: lengths={summary['lengths']}, factored={summary['factored']}, "
            f"half_degree={summary.get('half_degree', False)}, const_bits={summary['const_bits']}, "
            f"var_bits={summary['var_bits']}, off={report['auto_off_strategy']}"
        )
        lines.append(f"  Fields: {summary['fields']}")
        aev = report["auto_roundtrip"]
        lines.append(
            f"Auto-Inferred roundtrip (±{report['jitter_us']}us): {aev['passed']}/{aev['tested']} "
            f"({aev['accuracy'] * 100:.1f}%, missed={aev['missed']}, wrong={aev['wrong']})"
        )
        for fail in aev.get("failures", ()):
            lines.append(f"  Sample failure: {fail}")
    else:
        lines.append("Auto-Inferred summary: None")
    if report["warnings"]:
        lines.append("Warnings:")
        for warn in report["warnings"]:
            lines.append(f"  - {warn}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path, help="Path to a SmartIR climate JSON codebook file")
    parser.add_argument("--code", type=int, help="Built-in or custom numeric climate device_code")
    parser.add_argument("--jitter", type=int, default=50, help="Simulated per-pulse jitter in microseconds (default: 50)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    args = parser.parse_args(argv)

    if (args.file is None) == (args.code is None):
        parser.error("Specify either a JSON file path or --code <device_code>")

    report = diagnose_codebook(file_path=args.file, device_code=args.code, jitter_us=max(0, args.jitter))
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_report(report))

    active_eval = report["hardcoded_roundtrip"] if report["hardcoded_protocols"] else report["auto_roundtrip"]
    if report["active_decoder"] == "none" or (active_eval and active_eval["accuracy"] < 0.90):
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as err:
        print(f"diagnose_auto_decoder: {err}", file=sys.stderr)
        raise SystemExit(1)
