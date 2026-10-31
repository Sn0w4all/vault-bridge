import datetime as dt
import io
import subprocess
import tarfile

import pytest

import vps_guard as g

TODAY = dt.date(2026, 11, 1)
OK = {"bridge": "true", "stt": "true", "api": "200", "disk_free_mb": "3000"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "HOME", tmp_path)
    monkeypatch.setattr(g, "STATE", tmp_path / "guard.json")
    monkeypatch.setattr(g, "BACKUPS", tmp_path / "vps-backups")
    alerts = []
    monkeypatch.setattr(g, "alert", alerts.append)
    monkeypatch.setattr(g, "log", lambda text: None)
    monkeypatch.setattr(g, "obsidian_problem", lambda: None)
    return alerts


def archive(*names):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    return buf.getvalue()


def fake_ssh(monkeypatch, payload=None, fail=False):
    def run(cmd, stdout=None, **kw):
        if fail:
            raise subprocess.CalledProcessError(255, cmd)
        stdout.write(payload)

    monkeypatch.setattr(g.subprocess, "run", run)


@pytest.mark.parametrize("status,expected", [
    (OK, []),
    (None, ["сервер недоступен"]),
    ({**OK, "bridge": "false"}, ["контейнер бота"]),
    ({**OK, "stt": "false"}, ["контейнер stt"]),
    ({**OK, "api": "000"}, ["API бота"]),
    ({**OK, "disk_free_mb": "900"}, ["900 МБ"]),
    ({**OK, "vault_sync": "false"}, ["vault-sync"]),
    ({**OK, "vault_sync": "true", "vault_sync_mb": "21"}, []),
    ({}, ["контейнер бота", "контейнер stt", "API бота"]),
])
def test_problems(status, expected):
    found = g.problems(status)
    assert len(found) == len(expected)
    assert all(e in f for e, f in zip(expected, found))


def test_one_failed_check_stays_quiet_then_alert_once_then_recovery(home, monkeypatch):
    monkeypatch.setattr(g, "fetch_status", lambda: None)
    g.run(TODAY)
    assert home == []                     # a Mac just waking up without network
    g.run(TODAY)
    assert len(home) == 1 and "сервер недоступен" in home[0]
    g.run(TODAY)
    assert len(home) == 1                 # no repeat every hour

    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    g.run(TODAY)
    assert len(home) == 2 and "снова в порядке" in home[1]


def test_recovered_blip_never_alerts(home, monkeypatch):
    monkeypatch.setattr(g, "fetch_status", lambda: None)
    g.run(TODAY)
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    g.run(TODAY)
    assert home == []


def test_backup_runs_once_a_day_and_rotates(home, monkeypatch):
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json", "./files/1.ogg"))
    g.BACKUPS.mkdir()
    for i in range(1, 21):
        (g.BACKUPS / f"vps-2026-10-{i:02d}.tar.gz").write_bytes(b"old")
    calls = []
    monkeypatch.setattr(g, "fetch_status", lambda: calls.append(1) or OK)

    assert g.run(TODAY) == []
    kept = sorted(p.name for p in g.BACKUPS.glob("vps-*.tar.gz"))
    assert len(kept) == g.KEEP and kept[-1] == "vps-2026-11-01.tar.gz"
    assert (g.BACKUPS / kept[-1]).stat().st_mode & 0o777 == 0o600

    monkeypatch.setattr(g, "backup", lambda today: pytest.fail("second backup today"))
    assert g.run(TODAY) == []


def test_incomplete_archive_is_rejected_and_nothing_replaced(home, monkeypatch):
    fake_ssh(monkeypatch, archive("./env"))
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    found = g.run(TODAY)
    assert "бэкап не получился" in found[0] and "bridge.db" in found[0]
    assert list(g.BACKUPS.iterdir()) == []


def test_corrupt_or_failed_transfer_leaves_no_file(home, monkeypatch):
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    fake_ssh(monkeypatch, b"not a tar")
    assert "бэкап не получился" in g.run(TODAY)[0]
    fake_ssh(monkeypatch, fail=True)
    assert "бэкап не получился" in g.run(TODAY)[0]
    assert list(g.BACKUPS.iterdir()) == []


def test_load_env_ignores_comments(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# a=b\nTOKEN=1:x=y\n\nGROUP_ID=-100\n")
    assert g.load_env(env) == {"TOKEN": "1:x=y", "GROUP_ID": "-100"}
    assert g.load_env(tmp_path / "missing") == {}


@pytest.mark.parametrize("listing,bad", [
    (f"{g.OBSIDIAN_BIN} --proxy-server=http://127.0.0.1:7890\n/usr/bin/other", False),
    (f"{g.OBSIDIAN_BIN}\n{g.OBSIDIAN_BIN[:-8]}x", True),
    ("/usr/bin/other", False),  # not running is fine: nothing is syncing or pretending to
])
def test_obsidian_without_proxy_is_a_problem(monkeypatch, listing, bad):
    result = type("R", (), {"stdout": listing})
    monkeypatch.setattr(g.subprocess, "run", lambda *a, **k: result)
    assert bool(g.obsidian_problem()) is bad


def test_obsidian_problem_alerts_without_blocking_the_backup(home, monkeypatch):
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    monkeypatch.setattr(g, "obsidian_problem", lambda: "Obsidian без прокси")
    assert g.run(TODAY) == ["Obsidian без прокси"]
    assert g.load_state()["last_backup"] == TODAY.isoformat()
    g.run(TODAY)
    assert "Obsidian без прокси" in home[0]


def test_probe_memory_is_recorded(home, monkeypatch):
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    monkeypatch.setattr(g, "fetch_status", lambda: {**OK, "vault_sync": "true", "vault_sync_mb": "21", "vault_sync_restarts": "0"})
    g.run(TODAY)
    assert "21 MB restarts=0" in (g.HOME / "vault-sync-memory.log").read_text()
