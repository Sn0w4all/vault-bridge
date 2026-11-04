import datetime as dt
import io
import sqlite3
import subprocess
import tarfile

import pytest

import vps_guard as g

TODAY = dt.date(2026, 11, 1)
REAL_RESTART = g.restart_obsidian
OK = {"bridge": "true", "stt": "true", "api": "200", "disk_free_mb": "3000"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "HOME", tmp_path)
    monkeypatch.setattr(g, "STATE", tmp_path / "guard.json")
    monkeypatch.setattr(g, "BACKUPS", tmp_path / "vps-backups")
    monkeypatch.setattr(g, "SNAPSHOTS", tmp_path / "vault-backups")
    monkeypatch.setattr(g, "CONFIG", tmp_path / "config.toml")
    alerts = []
    monkeypatch.setattr(g, "alert", alerts.append)
    monkeypatch.setattr(g, "log", lambda text: None)
    monkeypatch.setattr(g, "obsidian_problem", lambda: None)
    monkeypatch.setattr(g, "restart_obsidian", lambda: False)
    return alerts


def archive(*names):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    return buf.getvalue()


def fake_ssh(monkeypatch, payload=None, fail=False, stderr=b""):
    def run(cmd, stdout=None, **kw):
        if fail:
            raise subprocess.CalledProcessError(255, cmd, stderr=stderr)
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
    ({**OK, "vault_sync_errors": "0"}, []),
    ({**OK, "web": "true", "web_https": "200"}, []),
    ({**OK, "web": "false", "web_https": "000"}, ["контейнер web"]),
    ({**OK, "web": "true", "web_https": "000"}, ["веб задач не отвечает (код 000)"]),
    ({**OK, "vault_sync_errors": "3"}, ["Obsidian Sync"]),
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


def test_restarted_obsidian_is_reported_once_and_is_not_a_problem(home, monkeypatch):
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    monkeypatch.setattr(g, "obsidian_problem", lambda: "Obsidian без прокси")
    monkeypatch.setattr(g, "restart_obsidian", lambda: True)
    assert g.run(TODAY) == []
    assert len(home) == 1 and "перезапущен" in home[0]
    assert g.load_state()["fails"] == 0


class FakeMac:
    """pgrep answers come from `running`: True while the app is up."""

    def __init__(self, monkeypatch, running, proxy=True):
        self.calls, self.running = [], list(running)
        monkeypatch.setattr(g.subprocess, "run", self.run)
        monkeypatch.setattr(g.time, "sleep", lambda s: None)
        monkeypatch.setattr(g, "obsidian_problem", lambda: None)

        def connect(addr, timeout):
            if not proxy:
                raise ConnectionRefusedError
            return type("S", (), {"close": lambda self: None})()

        monkeypatch.setattr(g.socket, "create_connection", connect)

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        code = 0
        if cmd[0] == "pgrep":
            code = 0 if self.running.pop(0) else 1
        return type("R", (), {"returncode": code, "stdout": ""})

    def ran(self, name):
        return [c for c in self.calls if c[0] == name]


def test_restart_quits_gently_and_opens_with_the_proxy(monkeypatch):
    mac = FakeMac(monkeypatch, [True, False, True])
    assert REAL_RESTART() is True
    assert mac.ran("pkill") == [["pkill", "-TERM", "-x", "Obsidian"]]
    assert "--proxy-server=http://127.0.0.1:7890" in mac.ran("open")[0]


def test_dead_proxy_leaves_obsidian_alone(monkeypatch):
    mac = FakeMac(monkeypatch, [], proxy=False)
    assert REAL_RESTART() is False
    assert mac.calls == []


def test_app_that_refuses_to_quit_is_not_opened_twice(monkeypatch):
    mac = FakeMac(monkeypatch, [True] * g.QUIT_WAIT_SEC)
    assert REAL_RESTART() is False
    assert mac.ran("open") == []


def test_app_that_did_not_come_back_is_a_failure(monkeypatch):
    FakeMac(monkeypatch, [False, False])
    assert REAL_RESTART() is False


def test_timeout_during_restart_does_not_crash_the_guard(monkeypatch):
    mac = FakeMac(monkeypatch, [])

    def stuck(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(g.subprocess, "run", stuck)
    assert REAL_RESTART() is False
    assert mac.calls == []


def sync_state(when):
    db = sqlite3.connect(g.HOME / "state.db")
    db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
    if when:
        db.execute("INSERT OR REPLACE INTO kv VALUES ('last_success', ?)", (when,))
    db.commit()
    db.close()


@pytest.mark.parametrize("last,alarm", [
    ("2026-11-01", False), ("2026-10-31", False), ("2026-10-30", True), ("2026-10-01", True),
])
def test_stale_wiki_build_is_noticed(home, monkeypatch, last, alarm):
    g.HOME.mkdir(exist_ok=True)
    sync_state(last)
    assert bool(g.sync_problem(TODAY)) is alarm


def test_no_state_or_no_run_yet_is_not_a_problem(home):
    assert g.sync_problem(TODAY) is None
    sync_state(None)
    assert g.sync_problem(TODAY) is None


def test_stale_build_reaches_the_alert(home, monkeypatch):
    sync_state("2026-10-01")
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    g.run(TODAY)
    g.run(TODAY)
    assert "вики не собиралась" in home[0]


def test_probe_memory_is_recorded(home, monkeypatch):
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    monkeypatch.setattr(g, "fetch_status", lambda: {**OK, "vault_sync": "true", "vault_sync_mb": "21", "vault_sync_restarts": "0"})
    g.run(TODAY)
    assert "21 MB restarts=0" in (g.HOME / "vault-sync-memory.log").read_text()


@pytest.fixture
def vault(home, tmp_path, monkeypatch):
    root = tmp_path / "vault"
    for name in ("Work/a.md", "Work/b.md", "Inbox/Work/c.md", "Wiki/Work/d.md"):
        path = root / "TWH" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    (root / "TWH/.DS_Store").write_text("x")
    (root / "1. Pers").mkdir()
    (root / "1. Pers/private.md").write_text("x")
    g.CONFIG.write_text(f'vault = "{root}"\napi_token = "t"\n')
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    return root


def snapshots():
    return sorted(p.name for p in g.SNAPSHOTS.glob("twh-*.tar.gz"))


def test_snapshot_holds_twh_only_once_a_day(vault):
    assert g.run(TODAY) == []
    assert snapshots() == ["twh-2026-11-01.tar.gz"]
    path = g.SNAPSHOTS / snapshots()[0]
    assert path.stat().st_mode & 0o777 == 0o600
    with tarfile.open(path) as tar:
        names = tar.getnames()
    assert "TWH/Work/a.md" in names and "TWH/Inbox/Work/c.md" in names
    assert not any("private" in n or "DS_Store" in n for n in names)
    assert g.load_state()["twh_files"] == 4

    g.run(TODAY)
    assert len(snapshots()) == 1
    g.run(TODAY + dt.timedelta(days=1))
    assert len(snapshots()) == 2


def test_old_snapshots_rotate_and_the_manual_backup_stays(vault):
    g.SNAPSHOTS.mkdir()
    (g.SNAPSHOTS / "vault-2026-10-31.tar.gz").write_bytes(b"manual")
    for i in range(1, 21):
        (g.SNAPSHOTS / f"twh-2026-10-{i:02d}.tar.gz").write_bytes(b"old")
    g.run(TODAY)
    assert len(snapshots()) == g.KEEP and snapshots()[-1] == "twh-2026-11-01.tar.gz"
    assert (g.SNAPSHOTS / "vault-2026-10-31.tar.gz").exists()


def test_mass_deletion_alerts_and_keeps_good_snapshots(home, vault):
    g.run(TODAY)
    (vault / "TWH/Work/a.md").unlink()
    (vault / "TWH/Work/b.md").unlink()
    (vault / "TWH/Inbox/Work/c.md").unlink()

    tomorrow = TODAY + dt.timedelta(days=1)
    found = g.run(tomorrow)
    assert "осталось 1 файлов из 4" in found[0]
    assert snapshots() == ["twh-2026-11-01.tar.gz"]        # no snapshot of the damage
    g.run(tomorrow)
    assert "осталось 1" in home[0]


def test_half_of_the_files_gone_is_still_fine(vault):
    g.run(TODAY)
    (vault / "TWH/Work/a.md").unlink()
    (vault / "TWH/Work/b.md").unlink()
    assert g.run(TODAY + dt.timedelta(days=1)) == []


def test_owner_can_accept_a_deliberate_clean_up(vault):
    g.run(TODAY)
    for name in ("Work/a.md", "Work/b.md", "Inbox/Work/c.md"):
        (vault / "TWH" / name).unlink()
    tomorrow = TODAY + dt.timedelta(days=1)
    assert g.run(tomorrow)                                 # alarm first
    assert g.run(tomorrow, force_backup=True) == []
    assert g.load_state()["twh_files"] == 1
    assert g.run(tomorrow) == []


def test_vanished_vault_folder_is_a_problem(vault):
    import shutil

    g.run(TODAY)
    shutil.rmtree(vault / "TWH")
    assert "осталось 0" in g.run(TODAY + dt.timedelta(days=1))[0]


def test_failed_snapshot_is_reported_and_retried(vault, monkeypatch):
    def broken(today, path):
        raise OSError("disk full")

    real = g.snapshot
    monkeypatch.setattr(g, "snapshot", broken)
    assert "снимок TWH не получился" in g.run(TODAY)[0]
    monkeypatch.setattr(g, "snapshot", real)
    assert g.run(TODAY) == [] and len(snapshots()) == 1


def test_no_config_means_no_snapshot(home, monkeypatch):
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    fake_ssh(monkeypatch, archive("./bridge.db", "./env", "./google-sa.json"))
    assert g.run(TODAY) == []
    assert not g.SNAPSHOTS.exists()


def test_failed_backup_says_why_instead_of_the_command(home, monkeypatch):
    err = b"debug1: x\nclient_loop: send disconnect: Broken pipe\n"
    fake_ssh(monkeypatch, fail=True, stderr=err)
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    found = g.run(TODAY)
    assert found == ["бэкап не получился: код 255: client_loop: send disconnect: Broken pipe"]


def test_backup_that_failed_after_a_sleep_says_how_long_it_took(home, monkeypatch):
    clock = iter([1_000.0, 1_000.0 + 114 * 60])
    monkeypatch.setattr(g.time, "time", lambda: next(clock))
    fake_ssh(monkeypatch, fail=True)
    monkeypatch.setattr(g, "fetch_status", lambda: OK)
    assert g.run(TODAY) == ["бэкап не получился: код 255 (шёл 114 мин, Mac мог уснуть)"]


@pytest.mark.parametrize("exc,reason", [
    (subprocess.TimeoutExpired(["ssh"], 300), "нет ответа за 300 с"),
    (subprocess.CalledProcessError(1, ["ssh"], stderr="одна\n\nпоследняя\n\n"), "код 1: последняя"),
    (subprocess.CalledProcessError(255, ["ssh"]), "код 255"),
    (RuntimeError("в архиве нет: env"), "в архиве нет: env"),
    (OSError(), "OSError"),
])
def test_failure_reason(exc, reason):
    assert g.failure_reason(exc) == reason
