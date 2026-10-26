"""SSH local port-forward to the bridge API on the VPS (key auth, nothing exposed)."""
from __future__ import annotations

import contextlib
import socket
import subprocess
import time
from collections.abc import Iterator


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


@contextlib.contextmanager
def tunnel(ssh_host: str, remote_port: int, timeout: float = 20.0) -> Iterator[str]:
    """Yield a base URL that reaches 127.0.0.1:<remote_port> on ``ssh_host``."""
    port = _free_port()
    proc = subprocess.Popen(
        [
            "ssh", "-N",
            "-L", f"{port}:127.0.0.1:{remote_port}",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ConnectTimeout=15",
            ssh_host,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + timeout
        while not _port_open(port):
            if proc.poll() is not None:
                err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                raise ConnectionError(f"ssh tunnel exited: {err.strip()}")
            if time.monotonic() > deadline:
                raise ConnectionError("ssh tunnel did not come up in time")
            time.sleep(0.3)
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
