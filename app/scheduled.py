"""Support for the macOS launchd scheduled run command."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from app.config import AppConfig
from app.notifications.telegram import send_summary
from app.utils.logger import redact_secrets

LOG = logging.getLogger(__name__)
LOCK_MAX_AGE = timedelta(hours=3)
FAILURE_NOTICE_INTERVAL = timedelta(hours=12)
STALE_AFTER = timedelta(hours=36)
LOG_NAME = re.compile(r"^applysense-(\d{4}-\d{2}-\d{2})\.log$")


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_lock(lock_path: Path, *, now: datetime | None = None) -> bool:
    """Create a PID lock, replacing stale locks. Return False when another run owns it."""
    now = _aware(now or datetime.now(timezone.utc))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "started_at": now.isoformat(),
    }
    encoded = json.dumps(payload).encode("utf-8")
    for _attempt in range(3):
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                existing = json.loads(lock_path.read_text(encoding="utf-8"))
                pid = int(existing["pid"])
                started_at = datetime.fromisoformat(existing["started_at"])
                stale = now - _aware(started_at) > LOCK_MAX_AGE or not _pid_exists(pid)
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                stale = True
            if not stale:
                return False
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(descriptor, "wb") as lock_file:
            lock_file.write(encoded)
            lock_file.flush()
            os.fsync(lock_file.fileno())
        return True
    return False


def release_lock(lock_path: Path) -> None:
    try:
        saved = json.loads(lock_path.read_text(encoding="utf-8"))
        if int(saved.get("pid", -1)) == os.getpid():
            lock_path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return


def prepare_log_file(logs_dir: Path, *, now: datetime | None = None) -> Path:
    now = _aware(now or datetime.now().astimezone())
    logs_dir.mkdir(parents=True, exist_ok=True)
    today = now.astimezone().date()
    oldest_kept = today - timedelta(days=13)
    for path in logs_dir.iterdir():
        match = LOG_NAME.fullmatch(path.name)
        if not match or not path.is_file():
            continue
        try:
            log_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if log_date < oldest_kept:
            path.unlink()
    return logs_dir / f"applysense-{today.isoformat()}.log"


def _read_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _telegram_sender(config: AppConfig, message: str) -> bool:
    if not config.telegram.enabled:
        LOG.warning("Telegram is disabled; scheduled status message was not sent")
        return False
    config.require_telegram()
    token = config.telegram.bot_token.get_secret_value()
    return asyncio.run(
        send_summary(token, config.telegram.chat_id, message, delay_before=False)
    )


def _send_once(
    config: AppConfig,
    state: dict,
    state_path: Path,
    key: str,
    message: str,
    *,
    now: datetime,
    sender: Callable[[AppConfig, str], bool],
) -> bool:
    last_sent = state.get(key)
    if last_sent:
        try:
            sent_at = _aware(datetime.fromisoformat(last_sent))
            if now - sent_at < FAILURE_NOTICE_INTERVAL:
                return False
        except (TypeError, ValueError):
            pass
    state[key] = now.isoformat()
    _write_state(state_path, state)
    try:
        sender(config, message)
    except Exception:
        LOG.warning("Could not send scheduled status message")
    return True


def run_scheduled(
    config: AppConfig,
    run_callable: Callable[..., int],
    *,
    lock_path: Path,
    logs_dir: Path,
    now: datetime | None = None,
    sender: Callable[[AppConfig, str], bool] | None = None,
) -> int:
    now = _aware(now or datetime.now(timezone.utc))
    state_path = logs_dir / "scheduled-state.json"
    if not acquire_lock(lock_path, now=now):
        LOG.info("ApplySense scheduled run skipped: another run holds the lock")
        return 0

    log_path = prepare_log_file(logs_dir, now=now)
    root_logger = logging.getLogger()
    handler = logging.FileHandler(log_path, encoding="utf-8")
    from app.utils.logger import SecretRedactionFilter
    handler.addFilter(SecretRedactionFilter())
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    ))
    root_logger.addHandler(handler)
    active_sender = sender or _telegram_sender
    try:
        state = _read_state(state_path)
        last_success_raw = state.get("last_success_at")
        if last_success_raw:
            try:
                last_success = _aware(datetime.fromisoformat(last_success_raw))
                if now - last_success > STALE_AFTER:
                    gap_key = last_success.isoformat()
                    if state.get("staleness_notice_for") != gap_key:
                        state["staleness_notice_for"] = gap_key
                        _write_state(state_path, state)
                        try:
                            active_sender(
                                config,
                                f"ApplySense had not run since {last_success.astimezone().date().isoformat()}",
                            )
                        except Exception:
                            LOG.warning("Could not send scheduled staleness message")
            except (TypeError, ValueError):
                LOG.warning("Ignoring invalid last-success timestamp in scheduled state")

        try:
            run_callable(
                config,
                notify=True,
                _scheduled_check_all_sources=True,
            )
        except Exception as exc:
            reason = " ".join(redact_secrets(str(exc)).split())[:120] or type(exc).__name__
            LOG.exception("Scheduled ApplySense run failed: %s", reason)
            _send_once(
                config,
                state,
                state_path,
                "failure_notice_at",
                f"ApplySense run failed: {reason}, see logs",
                now=now,
                sender=active_sender,
            )
            return 1

        state["last_success_at"] = datetime.now(timezone.utc).isoformat()
        _write_state(state_path, state)
        return 0
    finally:
        root_logger.removeHandler(handler)
        handler.close()
        release_lock(lock_path)
