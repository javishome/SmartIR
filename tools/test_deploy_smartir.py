"""Offline check of the exact shell transaction sent to the HC."""

from pathlib import Path
import os
import subprocess
import tempfile

from deploy_smartir import PREPARE, ROLLBACK, SWAP


def run(script, config, deploy_id, mode=None, env=None):
    args = ["sh", "-s", "--", str(config), deploy_id]
    if mode is not None:
        args.append(str(mode))
    subprocess.run(args, input=script, text=True, check=True, env=env, capture_output=True)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = root / "config with spaces"
        target = config / "custom_components" / "smartir"
        target.mkdir(parents=True)
        (target / "manifest.json").write_text("old")
        (target / "codes" / "climate").mkdir(parents=True)
        (target / "codes" / "climate" / "90002.json").write_text("custom samsung")
        profile = config / "javis_ir" / "codes" / "climate" / "90001.json"
        profile.parent.mkdir(parents=True)
        profile.write_text("old profile")
        bindir = root / "bin"
        bindir.mkdir()
        ha = bindir / "ha"
        ha.write_text("#!/bin/sh\nexit 0\n")
        ha.chmod(0o755)
        env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"])

        for deploy_id, mode in (("test-one", 1), ("test-two", 0)):
            run(PREPARE, config, deploy_id, mode, env)
            stage = config / f".smartir-stage-{deploy_id}"
            staged_code = stage / "smartir"
            staged_code.mkdir()
            (staged_code / "manifest.json").write_text(deploy_id)
            if mode:
                (stage / "profile.json").write_text("new profile")
            run(SWAP, config, deploy_id, mode, env)
            assert (target / "manifest.json").read_text() == deploy_id
            assert (target / "codes" / "climate" / "90002.json").read_text() == "custom samsung"
            assert profile.read_text() == ("new profile" if mode else "old profile")
            run(ROLLBACK, config, deploy_id, env=env)
            assert (target / "manifest.json").read_text() == "old"
            assert (target / "codes" / "climate" / "90002.json").read_text() == "custom samsung"
            assert profile.read_text() == "old profile"

        profile.unlink()
        run(PREPARE, config, "test-three", 1, env)
        stage = config / ".smartir-stage-test-three"
        (stage / "smartir").mkdir()
        (stage / "smartir" / "manifest.json").write_text("new")
        (stage / "profile.json").write_text("new profile")
        run(SWAP, config, "test-three", 1, env)
        assert profile.read_text() == "new profile"
        run(ROLLBACK, config, "test-three", env=env)
        assert not profile.exists()
        assert (target / "manifest.json").read_text() == "old"

        # A stale backup must not replace a newer active deployment.
        current = config / ".smartir-deploy-current"
        current.write_text("another-deployment\n")
        result = subprocess.run(
            ["sh", "-s", "--", str(config), "test-one"],
            input=ROLLBACK, text=True, env=env, capture_output=True,
        )
        assert result.returncode != 0
        assert (target / "manifest.json").read_text() == "old"
    print("deploy/rollback transaction: PASS")


if __name__ == "__main__":
    main()
