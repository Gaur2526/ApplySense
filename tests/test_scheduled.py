from __future__ import annotations

import json
import os
import plistlib
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import app.cli as cli
import app.main as main
from app.config import AppConfig
from app.scheduled import acquire_lock, prepare_log_file, run_scheduled


ROOT = Path(__file__).resolve().parents[1]


def config():
    return AppConfig.model_validate({
        "filters": {"keywords": ["software engineer"]},
        "telegram": {"enabled": False},
    })


def test_lock_acquisition_and_stale_lock_replacement(tmp_path):
    lock = tmp_path / "scheduled.lock"
    now = datetime.now(timezone.utc)
    assert acquire_lock(lock, now=now)
    assert not acquire_lock(lock, now=now + timedelta(minutes=1))
    lock.unlink()

    lock.write_text(json.dumps({
        "pid": 2_000_000_000,
        "started_at": now.isoformat(),
    }), encoding="utf-8")
    assert acquire_lock(lock, now=now + timedelta(minutes=1))
    assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_old_lock_is_replaced_even_when_its_pid_exists(tmp_path):
    lock = tmp_path / "scheduled.lock"
    now = datetime.now(timezone.utc)
    lock.write_text(json.dumps({
        "pid": os.getpid(),
        "started_at": (now - timedelta(hours=4)).isoformat(),
    }), encoding="utf-8")
    assert acquire_lock(lock, now=now)
    assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_existing_lock_skips_run_with_one_log_line(tmp_path, caplog):
    lock = tmp_path / "data" / "scheduled.lock"
    now = datetime.now(timezone.utc)
    assert acquire_lock(lock, now=now)
    caplog.set_level("INFO", logger="app.scheduled")
    calls = []
    result = run_scheduled(
        config(),
        lambda *_args, **_kwargs: calls.append("run") or 0,
        lock_path=lock,
        logs_dir=tmp_path / "logs",
        now=now + timedelta(minutes=1),
        sender=lambda *_args: True,
    )
    assert result == 0
    assert calls == []
    assert caplog.messages == ["ApplySense scheduled run skipped: another run holds the lock"]
    lock.unlink()


def test_log_file_name_and_fourteen_day_retention(tmp_path):
    now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
    logs = tmp_path / "logs"
    logs.mkdir()
    old = logs / f"applysense-{(now.date() - timedelta(days=14)).isoformat()}.log"
    keep = logs / f"applysense-{(now.date() - timedelta(days=13)).isoformat()}.log"
    unrelated = logs / "other.log"
    for path in (old, keep, unrelated):
        path.write_text("test", encoding="utf-8")

    result = prepare_log_file(logs, now=now)
    assert result.name == f"applysense-{now.date().isoformat()}.log"
    assert not old.exists()
    assert keep.exists()
    assert unrelated.exists()


def test_failure_message_is_sent_once_per_twelve_hours(tmp_path):
    now = datetime.now(timezone.utc)
    messages = []
    calls = []

    def fail(_config, **_kwargs):
        calls.append("run")
        raise RuntimeError("fixture failure")

    sender = lambda _config, message: messages.append(message) or True
    lock = tmp_path / "data" / "scheduled.lock"
    logs = tmp_path / "logs"
    assert run_scheduled(config(), fail, lock_path=lock, logs_dir=logs, now=now, sender=sender) == 1
    assert run_scheduled(
        config(), fail, lock_path=lock, logs_dir=logs,
        now=now + timedelta(hours=11), sender=sender,
    ) == 1
    assert sum("ApplySense run failed:" in message for message in messages) == 1
    assert json.loads((logs / "scheduled-state.json").read_text())[
        "failure_notice_at"
    ] == now.isoformat()
    assert calls == ["run", "run"]


def test_staleness_message_is_sent_once_for_one_unbroken_gap(tmp_path):
    now = datetime.now(timezone.utc)
    logs = tmp_path / "logs"
    logs.mkdir()
    last_success = now - timedelta(hours=37)
    (logs / "scheduled-state.json").write_text(json.dumps({
        "last_success_at": last_success.isoformat(),
    }), encoding="utf-8")
    messages = []

    def fail(_config, **_kwargs):
        raise RuntimeError("run still failing")

    sender = lambda _config, message: messages.append(message) or True
    for offset in (timedelta(0), timedelta(hours=1)):
        assert run_scheduled(
            config(), fail, lock_path=tmp_path / "data" / "scheduled.lock",
            logs_dir=logs, now=now + offset, sender=sender,
        ) == 1
    stale_messages = [message for message in messages if message.startswith("ApplySense had not run since ")]
    assert stale_messages == [f"ApplySense had not run since {last_success.date().isoformat()}"]


def test_scheduled_run_uses_run_notify_path_without_force(tmp_path):
    calls = []

    def fake_run(app_config, **kwargs):
        calls.append((app_config, kwargs))
        return 0

    assert run_scheduled(
        config(), fake_run,
        lock_path=tmp_path / "data" / "scheduled.lock",
        logs_dir=tmp_path / "logs",
        now=datetime.now(timezone.utc),
        sender=lambda *_args: True,
    ) == 0
    assert calls[0][0].telegram.enabled is False
    assert calls[0][1] == {
        "notify": True,
        "_scheduled_check_all_sources": True,
    }


def test_cli_scheduled_run_passes_shared_run_function_without_force(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "load_config", lambda _path: config())
    monkeypatch.setattr(cli, "configure_logging", lambda _level: None)
    seen = []

    def fake_scheduled(app_config, run_callable, **kwargs):
        seen.append((app_config, run_callable, kwargs))
        return 0

    monkeypatch.setattr(cli, "run_scheduled", fake_scheduled)
    assert cli.main(["scheduled-run"]) == 0
    assert seen[0][1] is cli.run
    assert "force" not in seen[0][2]


def test_run_marks_all_source_failure_for_scheduler(monkeypatch):
    monkeypatch.setattr(main, "load_registry", lambda _path: [])

    async def failed_discovery(_config, *, stats, **_kwargs):
        stats["sources"]["greenhouse/example"] = {
            "status": "failed", "pending_details": 0,
        }
        stats["errors"] = 1
        return []

    monkeypatch.setattr(main, "discover", failed_discovery)
    with pytest.raises(RuntimeError, match="all configured sources failed"):
        main.run(config(), dry_run=True, _scheduled_check_all_sources=True)


def test_installer_generates_valid_plist_and_shell_scripts_parse(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    launchctl = fake_bin / "launchctl"
    launchctl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    launchctl.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
    }
    installer = ROOT / "scripts" / "install_launchd.sh"
    result = subprocess.run(
        ["bash", str(installer)], cwd=ROOT, env=env, capture_output=True, text=True, check=True
    )
    assert "Installed" in result.stdout
    plist_path = Path(env["HOME"]) / "Library" / "LaunchAgents" / "com.applysense.run.plist"
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["ProgramArguments"] == [
        str(ROOT / ".venv" / "bin" / "python"), "-m", "app.cli", "scheduled-run"
    ]
    assert plist["WorkingDirectory"] == str(ROOT)
    assert plist["StartCalendarInterval"] == [
        {"Hour": 10, "Minute": 0},
        {"Hour": 19, "Minute": 0},
    ]
    assert plist["StandardOutPath"] == str(ROOT / "logs" / "launchd-stdout.log")
    assert plist["StandardErrorPath"] == str(ROOT / "logs" / "launchd-stderr.log")
    for script in (installer, ROOT / "scripts" / "uninstall_launchd.sh"):
        subprocess.run(["bash", "-n", str(script)], check=True, capture_output=True, text=True)
