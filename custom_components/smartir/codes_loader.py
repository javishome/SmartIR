"""Two-tier SmartIR codebook lookup: on-disk custom codes/ first, then codes_builtin.zip."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import zipfile
import zlib

_LOGGER = logging.getLogger(__name__)

VALID_PLATFORMS = frozenset({"climate", "fan", "light", "media_player"})
BUILTIN_ZIP_PATH = Path(__file__).parent / "codes_builtin.zip"
CUSTOM_CODES_DIR = Path(__file__).parent / "codes"
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[tuple, tuple[dict, ...]] = {}
_MAX_CATALOG_CACHE = 8


def _file_stat_sig(path: Path) -> tuple[str, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_ino, st.st_mtime_ns, st.st_size)


def _dir_json_sig(climate_dir: Path) -> tuple[tuple[str, int, int, int], ...]:
    try:
        entries = list(os.scandir(climate_dir))
    except OSError:
        return ()
    sig = []
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            if not entry.is_file():
                continue
            st = entry.stat()
        except OSError:
            continue
        sig.append((entry.name, st.st_ino, st.st_mtime_ns, st.st_size))
    sig.sort()
    return tuple(sig)


def clear_catalog_cache() -> None:
    """Clear the cached climate catalog entries."""
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.clear()


def codebook_cache_signature(
    platform: str,
    device_code: int | str,
    *,
    custom_dir: Path | None = None,
    builtin_zip: Path | None = None,
) -> tuple:
    """Return a stat-based cache key for one codebook across disk custom dir and builtin zip."""
    code_str = _validate_lookup(platform, device_code)
    disk_path = (custom_dir or CUSTOM_CODES_DIR) / platform / f"{code_str}.json"
    zip_path = builtin_zip or BUILTIN_ZIP_PATH
    disk_sig = _file_stat_sig(disk_path)
    zip_sig = _file_stat_sig(zip_path)
    if disk_sig is not None:
        return ("disk", disk_sig, zip_sig)
    return ("zip", zip_sig)


def _read_zip_member_text(
    zip_path: Path,
    member: str,
    *,
    _zf: zipfile.ZipFile | None = None,
) -> str | None:
    if _zf is not None:
        try:
            with _zf.open(member, "r") as handle:
                return handle.read().decode("utf-8")
        except KeyError:
            return None
    if not zip_path.is_file():
        return None
    with zipfile.ZipFile(zip_path, "r") as zf:
        try:
            with zf.open(member, "r") as handle:
                return handle.read().decode("utf-8")
        except KeyError:
            return None


def _is_legacy_builtin_snapshot(disk_source: dict, builtin_source: dict) -> bool:
    """Return True when an on-disk codebook matches builtin or only lags in supportedModels."""
    if disk_source == builtin_source:
        return True
    if {k: v for k, v in disk_source.items() if k != "supportedModels"} != {
        k: v for k, v in builtin_source.items() if k != "supportedModels"
    }:
        return False
    disk_models = disk_source.get("supportedModels")
    builtin_models = builtin_source.get("supportedModels")
    if not isinstance(disk_models, list) or not isinstance(builtin_models, list) or not disk_models:
        return False
    return set(disk_models) <= set(builtin_models)


def _validate_lookup(platform: str, device_code: int | str) -> str:
    if platform not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported SmartIR platform: {platform}")
    if type(device_code) is bool:
        raise ValueError("Invalid device_code")
    if isinstance(device_code, int):
        if device_code <= 0:
            raise ValueError("device_code must be positive")
        return str(device_code)
    if isinstance(device_code, str):
        code_str = device_code.strip()
        if not code_str or not all(ch.isalnum() or ch in "-_" for ch in code_str):
            raise ValueError("Invalid device_code")
        return code_str
    raise ValueError("Invalid device_code")


def _broadlink_catalog_item(device_code: int, source: dict, *, custom: bool = False) -> dict | None:
    if (source.get("supportedController"), source.get("commandsEncoding")) != ("Broadlink", "Base64"):
        return None
    manufacturer = source.get("manufacturer")
    if isinstance(manufacturer, str):
        manufacturer = manufacturer.strip()
    if not isinstance(manufacturer, str) or not manufacturer:
        return None
    return {
        "device_code": device_code,
        "manufacturer": manufacturer,
        "models": tuple(source.get("supportedModels", ())),
        "custom": bool(custom),
    }


def load_codebook_text(
    platform: str,
    device_code: int | str,
    *,
    custom_dir: Path | None = None,
    builtin_zip: Path | None = None,
    _zf: zipfile.ZipFile | None = None,
) -> str | None:
    """Load raw codebook JSON text, preferring valid on-disk custom codes over codes_builtin.zip."""
    code_str = _validate_lookup(platform, device_code)
    disk_path = (custom_dir or CUSTOM_CODES_DIR) / platform / f"{code_str}.json"
    zip_path = builtin_zip or BUILTIN_ZIP_PATH
    member = f"{platform}/{code_str}.json"

    if disk_path.is_file():
        try:
            disk_text = disk_path.read_text(encoding="utf-8")
            parsed = json.loads(disk_text)
            if isinstance(parsed, dict):
                return disk_text
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        builtin_text = _read_zip_member_text(zip_path, member, _zf=_zf)
        if builtin_text is not None:
            _LOGGER.warning(
                "Ignoring invalid on-disk codebook %s; falling back to built-in bundle",
                disk_path,
            )
            return builtin_text
        return disk_path.read_text(encoding="utf-8")

    return _read_zip_member_text(zip_path, member, _zf=_zf)


def list_climate_catalog(
    *,
    custom_dir: Path | None = None,
    builtin_zip: Path | None = None,
) -> list[dict]:
    """Return sorted Broadlink/Base64 climate entries merged from built-in bundle and custom dir."""
    zip_path = builtin_zip or BUILTIN_ZIP_PATH
    climate_dir = (custom_dir or CUSTOM_CODES_DIR) / "climate"
    cache_key = (_file_stat_sig(zip_path), str(climate_dir), _dir_json_sig(climate_dir))
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
    if cached is not None:
        return [dict(item) for item in cached]

    by_code: dict[int, dict] = {}
    zf = zipfile.ZipFile(zip_path, "r") if zip_path.is_file() else None
    try:
        zip_infos: dict[str, zipfile.ZipInfo] = {}
        if zf is not None:
            zip_infos = {info.filename: info for info in zf.infolist()}
            if "catalog.json" in zip_infos:
                try:
                    entries = json.loads(zf.read("catalog.json").decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    entries = []
                if isinstance(entries, list):
                    for item in entries:
                        if not isinstance(item, dict):
                            continue
                        code = item.get("device_code")
                        manufacturer = item.get("manufacturer")
                        if isinstance(manufacturer, str):
                            manufacturer = manufacturer.strip()
                        if isinstance(code, int) and isinstance(manufacturer, str) and manufacturer:
                            by_code[code] = {
                                "device_code": code,
                                "manufacturer": manufacturer,
                                "models": tuple(item.get("models", ())),
                                "custom": False,
                            }
            else:
                for name in sorted(zip_infos):
                    if not name.startswith("climate/") or not name.endswith(".json"):
                        continue
                    stem = Path(name).stem
                    if not stem.isdigit():
                        continue
                    try:
                        source = json.loads(zf.read(name).decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if isinstance(source, dict):
                        item = _broadlink_catalog_item(int(stem), source)
                        if item is not None:
                            by_code[item["device_code"]] = item

        if climate_dir.is_dir():
            for path in sorted(
                climate_dir.glob("*.json"),
                key=lambda p: (0, int(p.stem)) if p.stem.isdigit() else (1, p.stem),
            ):
                if not path.stem.isdigit():
                    continue
                try:
                    disk_bytes = path.read_bytes()
                except OSError:
                    continue
                zinfo = zip_infos.get(f"climate/{path.name}")
                if zf is not None and zinfo is not None:
                    if (
                        len(disk_bytes) == zinfo.file_size
                        and (zlib.crc32(disk_bytes) & 0xFFFFFFFF) == zinfo.CRC
                        and disk_bytes == zf.read(zinfo)
                    ):
                        continue
                    try:
                        source = json.loads(disk_bytes)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(source, dict):
                        continue
                    try:
                        builtin_source = json.loads(zf.read(zinfo))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        builtin_source = None
                    if isinstance(builtin_source, dict) and _is_legacy_builtin_snapshot(source, builtin_source):
                        continue
                else:
                    try:
                        source = json.loads(disk_bytes)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(source, dict):
                        continue
                item = _broadlink_catalog_item(int(path.stem), source, custom=True)
                if item is not None:
                    by_code[item["device_code"]] = item
    finally:
        if zf is not None:
            zf.close()

    result = tuple(by_code[code] for code in sorted(by_code))
    with _CATALOG_CACHE_LOCK:
        if len(_CATALOG_CACHE) >= _MAX_CATALOG_CACHE:
            _CATALOG_CACHE.clear()
        _CATALOG_CACHE[cache_key] = result
    return [dict(item) for item in result]
