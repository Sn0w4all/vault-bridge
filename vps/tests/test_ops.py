"""Deploy and rollback scripts, run against a stand-in `docker` that records its calls."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parents[1] / "ops"


@pytest.fixture
def site(tmp_path):
    (tmp_path / "ops").mkdir()
    for name in ("deploy.sh", "rollback.sh"):
        shutil.copy(OPS / name, tmp_path / "ops" / name)
    (tmp_path / "ops" / "notify.sh").write_text('echo "$1" >> "$LOG.notify"\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool, body in (("docker", 'echo "$*" >> "$LOG"'), ("sleep", "true")):
        stub = bin_dir / tool
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    return tmp_path


def run(site, script, env_text):
    (site / ".env").write_text(env_text)
    log = site / "docker.log"
    env = os.environ | {"PATH": f"{site / 'bin'}:{os.environ['PATH']}", "LOG": str(log)}
    subprocess.run(["bash", str(site / "ops" / script)], env=env, check=True, capture_output=True)
    return log.read_text().splitlines()


def test_deploy_recreates_the_web_on_the_new_image(site):
    calls = run(site, "deploy.sh", "WEB_PASSWORD_HASH=pbkdf2_sha256:1:a:b\n")
    assert "image tag vault-bridge-bridge:latest vault-bridge-bridge:prev" in calls
    build = calls.index("compose -p vault-bridge --profile web up -d --build")
    assert calls[build + 1] == "compose -p vault-bridge --profile web up -d --no-deps --force-recreate web"


def test_deploy_without_a_password_leaves_the_web_off(site):
    calls = run(site, "deploy.sh", "WEB_PASSWORD_HASH=\n")
    assert "compose -p vault-bridge up -d --build" in calls
    assert not any("web" in c for c in calls)


def test_rollback_recreates_bot_and_web_from_the_saved_image(site):
    calls = run(site, "rollback.sh", "WEB_PASSWORD_HASH=pbkdf2_sha256:1:a:b\n")
    assert calls[1] == "image tag vault-bridge-bridge:prev vault-bridge-bridge:latest"
    assert calls[-1] == ("compose -p vault-bridge --profile web up -d --no-build --no-deps "
                         "--force-recreate bridge web")


def test_rollback_without_a_password_recreates_only_the_bot(site):
    calls = run(site, "rollback.sh", "")
    assert calls[-1] == "compose -p vault-bridge up -d --no-build --no-deps --force-recreate bridge"
