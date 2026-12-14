#!/usr/bin/env python3
"""Pack and verify the deterministic built-in SmartIR codebook archive."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import zipfile

VALID_PLATFORMS = ("climate", "fan", "light", "media_player")
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
FILE_MODE_ATTR = 0o644 << 16


def _sort_key(path: Path) -> tuple[int, int | str]:
    stem = path.stem
    return (0, int(stem)) if stem.isdigit() else (1, stem)


def _catalog_entry(device_code: int, source: dict) -> dict | None:
    if (source.get("supportedController"), source.get("commandsEncoding")) != ("Broadlink", "Base64"):
        return None
    manufacturer = source.get("manufacturer")
    if not isinstance(manufacturer, str) or not manufacturer:
        return None
    models = source.get("supportedModels")
    if not isinstance(models, list):
        models = list(models) if isinstance(models, tuple) else []
    return {
        "device_code": device_code,
        "manufacturer": manufacturer,
        "models": models,
    }


def _write_zip_entry(zf: zipfile.ZipFile, arcname: str, payload: bytes) -> None:
    info = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = FILE_MODE_ATTR
    zf.writestr(info, payload, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def pack_bundle(source_dir: Path, output_path: Path) -> dict[str, int]:
    """Validate source JSON codebooks and write a deterministic ZIP bundle."""
    if not source_dir.is_dir():
        raise ValueError(f"Source directory does not exist: {source_dir}")

    entries: list[tuple[str, bytes]] = []
    catalog: list[dict] = []
    counts: dict[str, int] = {}

    for platform in VALID_PLATFORMS:
        plat_dir = source_dir / platform
        if not plat_dir.is_dir():
            raise ValueError(f"Missing platform directory: {plat_dir}")
        files = sorted((p for p in plat_dir.iterdir() if p.is_file()), key=_sort_key)
        counts[platform] = 0
        for path in files:
            if path.name == ".DS_Store":
                continue
            if path.suffix != ".json":
                raise ValueError(f"Unexpected non-JSON file in {plat_dir}: {path.name}")
            raw_bytes = path.read_bytes()
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object in {path}")
            if platform == "climate" and path.stem.isdigit():
                entry = _catalog_entry(int(path.stem), parsed)
                if entry is not None:
                    catalog.append(entry)
            entries.append((f"{platform}/{path.name}", raw_bytes))
            counts[platform] += 1

    catalog.sort(key=lambda item: item["device_code"])
    catalog_bytes = (json.dumps(catalog, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(".zip.tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            _write_zip_entry(zf, "catalog.json", catalog_bytes)
            for arcname, payload in entries:
                _write_zip_entry(zf, arcname, payload)
        tmp_path.replace(output_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    return counts


def verify_bundle(bundle_path: Path) -> dict[str, int]:
    """Verify every JSON codebook and catalog index inside the bundle."""
    if not bundle_path.is_file():
        raise ValueError(f"Bundle not found: {bundle_path}")

    counts: dict[str, int] = {p: 0 for p in VALID_PLATFORMS}
    expected_catalog: list[dict] = []
    uncompressed_total = 0

    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = zf.namelist()
        if "catalog.json" not in names:
            raise ValueError("Bundle missing catalog.json")
        if len(names) != len(set(names)):
            raise ValueError("Duplicate entries in bundle")

        actual_catalog = json.loads(zf.read("catalog.json").decode("utf-8"))
        if not isinstance(actual_catalog, list):
            raise ValueError("catalog.json must be a JSON array")

        for info in zf.infolist():
            name = info.filename
            if "__pycache__" in name or name.endswith((".pyc", ".DS_Store")):
                raise ValueError(f"Forbidden entry in bundle: {name}")
            if name == "catalog.json":
                uncompressed_total += info.file_size
                continue
            parts = name.split("/")
            if len(parts) != 2 or parts[0] not in VALID_PLATFORMS or not parts[1].endswith(".json"):
                raise ValueError(f"Unexpected entry path in bundle: {name}")
            platform, filename = parts
            raw = zf.read(name).decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"Codebook must be a JSON object: {name}")
            counts[platform] += 1
            uncompressed_total += info.file_size
            stem = filename[:-5]
            if platform == "climate" and stem.isdigit():
                entry = _catalog_entry(int(stem), parsed)
                if entry is not None:
                    expected_catalog.append(entry)

    expected_catalog.sort(key=lambda item: item["device_code"])
    if actual_catalog != expected_catalog:
        raise ValueError("catalog.json does not match climate Broadlink Base64 entries")

    total = sum(counts.values())
    compressed = bundle_path.stat().st_size
    print(
        f"Verified {bundle_path}: {total} codebooks "
        f"(climate={counts['climate']}, fan={counts['fan']}, "
        f"light={counts['light']}, media_player={counts['media_player']}), "
        f"catalog={len(actual_catalog)}, raw={uncompressed_total:,} bytes, "
        f"zip={compressed:,} bytes"
    )
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser("pack", help="Pack codebooks into a deterministic zip bundle")
    p_pack.add_argument("--source", type=Path, required=True, help="Source codes directory")
    p_pack.add_argument("--output", type=Path, required=True, help="Output bundle zip path")

    p_verify = sub.add_parser("verify", help="Verify an existing codes_builtin.zip bundle")
    p_verify.add_argument("--bundle", type=Path, required=True, help="Bundle zip path")

    args = parser.parse_args(argv)
    if args.cmd == "pack":
        pack_bundle(args.source, args.output)
        verify_bundle(args.output)
    else:
        verify_bundle(args.bundle)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError, zipfile.BadZipFile) as err:
        print(f"build_codes_bundle: {err}", file=sys.stderr)
        raise SystemExit(1)
