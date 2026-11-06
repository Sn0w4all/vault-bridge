"""vault-sync/run.mjs: the wrapper around `ob` that marks each «Fully synced» for the watch."""
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

RUN = Path(__file__).parents[1] / "vault-sync" / "run.mjs"


@pytest.fixture
def node():
    found = shutil.which("node")
    if not found:
        pytest.skip("node is not installed")
    return found


def fake_ob(tmp_path, body: str) -> Path:
    ob = tmp_path / "ob"
    ob.write_text("#!/bin/sh\n" + body)
    ob.chmod(0o755)
    return ob


def start(node, tmp_path, ob):
    env = {**os.environ, "OB_BIN": str(ob), "SYNC_STATE": str(tmp_path / "ok")}
    return subprocess.Popen([node, str(RUN)], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def test_fully_synced_leaves_a_mark_and_output_passes_through(node, tmp_path):
    ob = fake_ob(tmp_path, 'echo "args: $*"\necho "Connecting..."\necho "Fully synced"\n'
                           'echo "Error: boom" >&2\nexit 3\n')
    out, err = start(node, tmp_path, ob).communicate(timeout=30)
    assert out.splitlines() == ["args: sync --continuous --path /vault", "Connecting...", "Fully synced"]
    assert err.strip() == "Error: boom"                    # ops/status.sh still counts it
    mark = (tmp_path / "ok").read_text().strip()
    assert mark.startswith("20") and mark.endswith("Z")
    assert not (tmp_path / "ok.tmp").exists()


def test_exit_code_of_ob_is_kept_so_docker_restarts_it(node, tmp_path):
    proc = start(node, tmp_path, fake_ob(tmp_path, "exit 3\n"))
    proc.communicate(timeout=30)
    assert proc.returncode == 3


def test_no_mark_while_ob_cannot_connect(node, tmp_path):
    ob = fake_ob(tmp_path, 'echo "Disconnected from server"\n'
                           'echo "Error: The connection to the server has encountered an error." >&2\n')
    start(node, tmp_path, ob).communicate(timeout=30)
    assert not (tmp_path / "ok").exists()


def test_stop_reaches_ob(node, tmp_path):
    seen = tmp_path / "stopped"
    ob = fake_ob(tmp_path, f'trap "echo yes > {seen}; exit 0" TERM\necho "Fully synced"\n'
                           'while true; do sleep 0.1; done\n')
    proc = start(node, tmp_path, ob)
    deadline = time.time() + 20
    while not (tmp_path / "ok").exists() and time.time() < deadline:
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)                       # what `docker stop` sends
    proc.communicate(timeout=30)
    assert seen.read_text().strip() == "yes" and proc.returncode == 0
