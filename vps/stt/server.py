"""Tiny HTTP front for the transcriber, reachable only on the compose network.

POST /transcribe {"name": "<file in FILES_DIR>"}
  200 {"text", "duration_s"} · 404 bad/missing name · 413 too long · 422 no audio track
  500/504 child failed / timed out
One job at a time. The model lives only in the child process (see transcribe.py), so the
idle container stays small and the host's other services keep their memory.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from aiohttp import web

HERE = Path(__file__).parent


def build_app(
    files_dir: Path,
    script: Path = HERE / "transcribe.py",
    max_audio_sec: int = 900,
    child_timeout_sec: int = 200,
) -> web.Application:
    lock = asyncio.Lock()

    async def transcribe(request: web.Request) -> web.Response:
        body = await request.json()
        name = str(body.get("name", ""))
        path = files_dir / name
        if not name or name != Path(name).name or not path.is_file():
            return web.json_response({"error": "bad_name"}, status=404)
        async with lock:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(script), str(path), str(max_audio_sec),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), child_timeout_sec)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return web.json_response({"error": "timeout"}, status=504)
        if proc.returncode == 3:
            return web.json_response({"error": "too_long"}, status=413)
        if proc.returncode == 4:
            return web.json_response({"error": "no_audio"}, status=422)
        if proc.returncode != 0:
            tail = err.decode(errors="replace")[-300:]
            return web.json_response({"error": "child_failed", "detail": tail}, status=500)
        return web.json_response(json.loads(out))

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app = web.Application()
    app.add_routes([web.post("/transcribe", transcribe), web.get("/health", health)])
    return app


if __name__ == "__main__":
    web.run_app(
        build_app(
            Path(os.environ.get("FILES_DIR", "/data/files")),
            max_audio_sec=int(os.environ.get("MAX_AUDIO_SEC", "900")),
            child_timeout_sec=int(os.environ.get("CHILD_TIMEOUT_SEC", "200")),
        ),
        host="0.0.0.0",
        port=8099,
        access_log=None,
    )
