#!/usr/bin/env python3
"""Deploy this SmartIR working tree to the test HC over SSH (key authentication)."""

import argparse
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "custom_components" / "smartir"
DEFAULT_HOST = "192.168.168.68"

PREPARE = r'''
set -eu
cfg=$1; id=$2; with_profile=$3
case "$cfg" in /*) ;; *) echo 'Config path must be absolute' >&2; exit 1;; esac
test -d "$cfg/custom_components/smartir" || { echo 'Existing SmartIR missing; wrong /config mount?' >&2; exit 1; }
test -f "$cfg/custom_components/smartir/manifest.json"
test -w "$cfg/custom_components" && test -w "$cfg"
if [ "$with_profile" = 1 ]; then
  test -d "$cfg/javis_ir" || test -w "$cfg"
fi
if ! command -v ha >/dev/null 2>&1 && ! command -v docker >/dev/null 2>&1; then
  echo 'Need ha CLI or docker to restart Home Assistant' >&2; exit 1
fi
stage="$cfg/.smartir-stage-$id"
test ! -e "$stage"
mkdir -m 700 "$stage"
'''

SWAP = r'''
set -eu
cfg=$1; id=$2; with_profile=$3
stage="$cfg/.smartir-stage-$id"
backups="$cfg/.smartir-deploy-backups"
backup="$backups/$id"
target="$cfg/custom_components/smartir"
profile="$cfg/javis_ir/codes/climate/90001.json"
current="$cfg/.smartir-deploy-current"
test -d "$stage/smartir" && test -f "$stage/smartir/manifest.json"
if [ "$with_profile" = 1 ]; then test -f "$stage/profile.json"; fi
mkdir -p "$backups"
mkdir -m 700 "$backup"
printf '%s\n' "$with_profile" > "$backup/profile-mode"
if [ -f "$current" ]; then cat "$current" > "$backup/previous-id"; else : > "$backup/previous-id"; fi
if [ "$with_profile" = 1 ]; then
  mkdir -p "$cfg/javis_ir/codes/climate"
  if [ -e "$profile" ] || [ -L "$profile" ]; then
    printf '1\n' > "$backup/had-profile"
  else
    printf '0\n' > "$backup/had-profile"
  fi
fi
restore_on_error() {
  status=$?
  if [ "$status" -ne 0 ]; then
    set +e
    if [ -e "$backup/smartir" ]; then
      if [ -e "$target" ]; then mv "$target" "$stage/failed-smartir"; fi
      mv "$backup/smartir" "$target"
    fi
    if [ "$with_profile" = 1 ] && [ -e "$backup/had-profile" ]; then
      if [ -e "$backup/profile.json" ] || [ -L "$backup/profile.json" ]; then
        if [ -e "$profile" ] || [ -L "$profile" ]; then mv "$profile" "$stage/failed-profile.json"; fi
        mv "$backup/profile.json" "$profile"
      elif [ "$(cat "$backup/had-profile")" = 0 ] && [ -e "$profile" ]; then
        mv "$profile" "$stage/failed-profile.json"
      fi
    fi
  fi
  exit "$status"
}
if [ -d "$target/codes" ] && [ ! -e "$stage/smartir/codes" ]; then
  cp -Rp "$target/codes" "$stage/smartir/codes"
fi
trap restore_on_error 0
mv "$target" "$backup/smartir"
if [ "$with_profile" = 1 ] && [ "$(cat "$backup/had-profile")" = 1 ]; then
  mv "$profile" "$backup/profile.json"
fi
mv "$stage/smartir" "$target"
if [ "$with_profile" = 1 ]; then mv "$stage/profile.json" "$profile"; fi
printf '%s\n' "$id" > "$current.tmp-$id"
mv "$current.tmp-$id" "$current"
trap - 0
rmdir "$stage"
printf 'Backup ID: %s\n' "$id"
'''

ROLLBACK = r'''
set -eu
cfg=$1; id=$2
backup="$cfg/.smartir-deploy-backups/$id"
current="$cfg/.smartir-deploy-current"
target="$cfg/custom_components/smartir"
profile="$cfg/javis_ir/codes/climate/90001.json"
test -f "$current" && test "$(cat "$current")" = "$id" || { echo 'Backup is not the active deployment' >&2; exit 1; }
test -d "$backup/smartir" && test -f "$backup/profile-mode"
test ! -e "$backup/deployed-smartir"
mode=$(cat "$backup/profile-mode")
if [ "$mode" = 1 ]; then
  test -f "$backup/had-profile"
  if [ "$(cat "$backup/had-profile")" = 1 ]; then
    test -e "$backup/profile.json" || test -L "$backup/profile.json"
  fi
fi
restore_on_error() {
  status=$?
  if [ "$status" -ne 0 ]; then
    set +e
    if [ -e "$backup/deployed-smartir" ]; then
      if [ -e "$target" ]; then mv "$target" "$backup/smartir"; fi
      mv "$backup/deployed-smartir" "$target"
    fi
    if [ "$mode" = 1 ]; then
      if [ "$(cat "$backup/had-profile")" = 1 ] && [ ! -e "$backup/profile.json" ] && [ -e "$profile" ]; then
        mv "$profile" "$backup/profile.json"
      fi
      if [ -e "$backup/deployed-profile.json" ] || [ -L "$backup/deployed-profile.json" ]; then
        mv "$backup/deployed-profile.json" "$profile"
      fi
    fi
    printf '%s\n' "$id" > "$current"
  fi
  exit "$status"
}
trap restore_on_error 0
mv "$target" "$backup/deployed-smartir"
mv "$backup/smartir" "$target"
if [ "$mode" = 1 ]; then
  if [ -e "$profile" ] || [ -L "$profile" ]; then mv "$profile" "$backup/deployed-profile.json"; fi
  if [ "$(cat "$backup/had-profile")" = 1 ]; then mv "$backup/profile.json" "$profile"; fi
fi
if [ -s "$backup/previous-id" ]; then
  cp "$backup/previous-id" "$current"
else
  rm "$current"
fi
trap - 0
printf 'Restored backup: %s\n' "$id"
'''

RESTART = r'''
set -eu
if command -v ha >/dev/null 2>&1; then
  ha core restart
else
  docker restart homeassistant
fi
'''


def remote(host, script, *args, archive=None, sudo=False):
    prefix = "sudo -n " if sudo else ""
    if archive is None:
        command = prefix + "sh -s -- " + " ".join(shlex.quote(str(arg)) for arg in args)
        data = script.encode()
    else:
        command = prefix + "tar --no-same-owner -xzf - -C " + shlex.quote(str(args[0]))
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command]
    if archive is None:
        result = subprocess.run(ssh, input=data, capture_output=True)
    else:
        result = subprocess.run(ssh, stdin=archive, capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or f"SSH failed ({result.returncode})")
    return result.stdout.decode(errors="replace").strip()


def config_path(host, override, sudo=False):
    if override:
        if not override.startswith("/") or override == "/":
            raise ValueError("--remote-config must be an absolute path")
        return override.rstrip("/")
    command = ("sudo -n " if sudo else "") + "docker inspect homeassistant --format '{{range .Mounts}}{{if eq .Destination \"/config\"}}{{.Source}}{{end}}{{end}}'"
    result = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command], capture_output=True, text=True)
    path = result.stdout.strip()
    if result.returncode or not path.startswith("/"):
        raise RuntimeError("Cannot find host /config mount; pass --remote-config /absolute/host/path")
    if path == "/":
        raise RuntimeError("Refusing to deploy into host filesystem root")
    return path.rstrip("/")


def bundle(profile):
    manifest = json.loads((SOURCE / "manifest.json").read_text())
    if manifest.get("domain") != "smartir" or not manifest.get("version"):
        raise ValueError("Invalid SmartIR manifest")
    if profile:
        payload = json.loads(profile.read_text())
        if payload.get("formatVersion") != 2 or not isinstance(payload.get("commands"), dict):
            raise ValueError("Profile must be a SmartIR v2 profile")
        if profile.is_symlink():
            raise ValueError("Profile symlink is not supported")
    with tempfile.NamedTemporaryFile(prefix="smartir-deploy-", suffix=".tar.gz", delete=False) as temp:
        os.chmod(temp.name, 0o600)
        name = temp.name
    try:
        with tarfile.open(name, "w:gz") as tar:
            for path in sorted(SOURCE.rglob("*")):
                if any(part == "__pycache__" for part in path.parts) or path.suffix == ".pyc" or path.name == ".DS_Store":
                    continue
                if path.is_symlink() or not (path.is_dir() or path.is_file()):
                    raise ValueError(f"Unsupported source file: {path}")
                tar.add(path, arcname=Path("smartir") / path.relative_to(SOURCE), recursive=False)
            if profile:
                tar.add(profile, arcname="profile.json", recursive=False)
        return Path(name), manifest["version"]
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "deploy", "rollback"))
    parser.add_argument("--ssh", default=DEFAULT_HOST, help="SSH user@host or ~/.ssh/config alias")
    parser.add_argument("--remote-config", help="host path mounted as HA /config; auto-detected with docker inspect")
    parser.add_argument("--sudo", action="store_true", help="run remote commands with passwordless sudo")
    parser.add_argument("--profile", type=Path, help="explicitly deploy experimental profile 90001.json")
    parser.add_argument("--backup-id", help="backup ID printed by deploy; required for rollback")
    args = parser.parse_args(argv)
    if args.action == "rollback":
        if not args.backup_id or not all(c.isalnum() or c in "-_" for c in args.backup_id):
            parser.error("rollback requires a valid --backup-id")
        cfg = config_path(args.ssh, args.remote_config, args.sudo)
        print(remote(args.ssh, ROLLBACK, cfg, args.backup_id, sudo=args.sudo))
        print("Restarting HA Core...")
        print(remote(args.ssh, RESTART, sudo=args.sudo))
        return
    if args.backup_id:
        parser.error("--backup-id is for rollback only")
    if args.profile and not args.profile.is_file():
        parser.error("--profile file does not exist")
    archive, version = bundle(args.profile)
    try:
        print(f"SmartIR {version}: {SOURCE} ({archive.stat().st_size:,} compressed bytes)")
        print(f"Target: {args.ssh}; profile: {args.profile or 'unchanged'}")
        if args.action == "plan":
            print("Plan only: no SSH connection or remote changes. Run with action 'deploy' to apply.")
            return
        cfg = config_path(args.ssh, args.remote_config, args.sudo)
        deploy_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
        print(f"Deployment ID: {deploy_id}; remote /config: {cfg}", flush=True)
        remote(args.ssh, PREPARE, cfg, deploy_id, int(bool(args.profile)), sudo=args.sudo)
        stage = f"{cfg}/.smartir-stage-{deploy_id}"
        with archive.open("rb") as input_file:
            remote(args.ssh, "", stage, archive=input_file, sudo=args.sudo)
        print(remote(args.ssh, SWAP, cfg, deploy_id, int(bool(args.profile)), sudo=args.sudo))
        if args.profile:
            print(f"Profile installed: {cfg}/javis_ir/codes/climate/90001.json")
        print("Restarting HA Core...")
        print(remote(args.ssh, RESTART, sudo=args.sudo))
        extra = " --sudo" if args.sudo else ""
        if args.remote_config:
            extra += " --remote-config " + shlex.quote(args.remote_config)
        print(f"Done. To restore: python3 tools/deploy_smartir.py rollback --ssh {shlex.quote(args.ssh)} --backup-id {deploy_id}{extra}")
    finally:
        archive.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"deploy_smartir: {error}", file=sys.stderr)
        sys.exit(1)
