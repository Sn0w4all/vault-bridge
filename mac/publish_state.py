#!/usr/bin/env python3
"""Move the record of notes sent to Telegram between this Mac and the bot (migration stage 3).

  uv run publish_state.py to-bot     before PUBLISH_NOTES is switched on
  uv run publish_state.py from-bot   on rollback, so the Mac does not send every note again
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

import httpx

from vault_bridge import config as config_mod
from vault_bridge.state import State
from vault_bridge.tunnel import tunnel

HOME = Path.home() / ".vault-bridge"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("direction", choices=["to-bot", "from-bot"])
    args = ap.parse_args()
    cfg = config_mod.load(Path(__file__).with_name("config.toml"))
    state = State(HOME / "state.db")
    headers = {"Authorization": f"Bearer {cfg.api_token}"}
    with tunnel(cfg.ssh_host, cfg.remote_port) as url:
        with httpx.Client(base_url=url, headers=headers, timeout=30, trust_env=False) as api:
            if args.direction == "to-bot":
                rows = state.db.execute("SELECT path FROM notes").fetchall()
                notes = {}
                for (path,) in rows:
                    n = dataclasses.asdict(state.note(path))
                    notes[path] = {k: n[k] for k in ("block", "hash", "msg_ids")}
                resp = api.post("/published", content=json.dumps({"notes": notes}))
                resp.raise_for_status()
                print("saved on the bot:", resp.json()["saved"])
            else:
                resp = api.get("/published")
                resp.raise_for_status()
                notes = resp.json()["notes"]
                for path, n in notes.items():
                    state.save_note(path, n["block"], n["hash"], n["msg_ids"])
                print("saved on the Mac:", len(notes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
