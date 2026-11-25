"""Run the harness wake-up loop from cron or launchd, without an agent."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from .audit import AuditLog
from .harness import Harness
from .settings import Settings, load_settings

logger = logging.getLogger(__name__)


def _data_dir(settings: Settings) -> Path:
    return settings.resolve(settings.audit_db).parent


def _configure_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        if getattr(handler, "_swingbot_monitor", False):
            root.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    file_handler = logging.FileHandler(
        data_dir / "monitor.log", encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler._swingbot_monitor = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    stream_handler._swingbot_monitor = True  # type: ignore[attr-defined]
    root.addHandler(stream_handler)


def _acquire_lock(path: Path) -> int | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _clock_now(clock: Callable[[], datetime] | None) -> datetime:
    now = datetime.now(timezone.utc) if clock is None else clock()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _record_failure(
    settings: Settings,
    *,
    ran_at: datetime,
    phase: str,
    exc: Exception,
    audit: AuditLog | None = None,
) -> None:
    code = "HARNESS_INIT_FAILED" if phase == "harness" else "RUN_WAKEUP_FAILED"
    steps = {
        "error": {
            "ok": False,
            "error": code,
            "message": f"{type(exc).__name__}: {exc}",
        }
    }
    warnings = [f"{phase} failed: {type(exc).__name__}: {exc}"]
    owned = audit is None
    target = audit
    try:
        if target is None:
            target = AuditLog(settings.resolve(settings.audit_db))
        target.record_wakeup(
            ran_at=ran_at,
            kind="monitor",
            steps=steps,
            executed=[],
            warnings=warnings,
        )
    except Exception:
        logger.exception("cannot record the monitor failure")
    finally:
        if owned and target is not None:
            target.close()


def _stop_unmonitored_warnings(briefing: dict[str, Any]) -> list[str]:
    portfolio = briefing.get("portfolio")
    if not isinstance(portfolio, dict):
        return []
    warnings: list[str] = []
    for position in portfolio.get("positions", []):
        try:
            qty = Decimal(str(position.get("qty", "0")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        if position.get("stale") is True or position.get("last_price") is None:
            symbol = position.get("symbol")
            if symbol:
                warning = f"STOP_UNMONITORED:{symbol}"
                if warning not in warnings:
                    warnings.append(warning)
    return warnings


def run_monitor(
    settings_path: str | Path,
    *,
    force: bool = False,
    source: Any | None = None,
    clock: Callable[[], datetime] | None = None,
) -> int:
    """Run one monitor cycle and return the process exit code."""
    settings = load_settings(settings_path)
    data_dir = _data_dir(settings)
    lock_fd = _acquire_lock(data_dir / "monitor.lock")
    if lock_fd is None:
        logger.info("another monitor run holds the lock; exiting")
        return 0

    harness: Harness | None = None
    try:
        try:
            harness = Harness(settings_path, source=source, clock=clock)
        except Exception as exc:
            logger.exception("monitor harness construction failed")
            _record_failure(
                settings,
                ran_at=_clock_now(clock),
                phase="harness",
                exc=exc,
            )
            return 1

        now = harness._now()
        status = harness.market_status(now)
        if not status["open"] and not force:
            reason = status["reason"]
            harness.audit.record_wakeup(
                ran_at=now,
                kind="skipped",
                steps={},
                executed=[],
                warnings=[f"market is closed: {reason}"],
            )
            logger.info("market is closed (%s); monitor skipped", reason)
            return 0

        try:
            result = harness.run_wakeup("monitor")
        except Exception as exc:
            logger.exception("monitor wake-up crashed")
            _record_failure(
                settings,
                ran_at=now,
                phase="run_wakeup",
                exc=exc,
                audit=harness.audit,
            )
            return 1

        steps = result.get("steps", {})
        briefing = result.get("briefing", {})
        executed = briefing.get("stops_executed", [])
        warnings = list(briefing.get("warnings", []))
        unmonitored = _stop_unmonitored_warnings(briefing)
        for warning in unmonitored:
            if warning not in warnings:
                warnings.append(warning)
        briefing["warnings"] = warnings
        harness.audit.record_wakeup(
            ran_at=harness._now(),
            kind="monitor",
            steps=steps,
            executed=executed,
            warnings=warnings,
        )
        failed = [
            name for name, step in steps.items() if not step.get("ok")
        ]
        if failed:
            logger.error("monitor wake-up failed steps: %s", ", ".join(failed))
            return 1
        if unmonitored:
            logger.warning(
                "stops cannot be monitored for: %s",
                ", ".join(item.split(":", 1)[1] for item in unmonitored),
            )
            return 2
        logger.info(
            "monitor wake-up complete; %d stops executed", len(executed)
        )
        return 0
    finally:
        if harness is not None:
            harness.close()
        _release_lock(lock_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the paper-trading monitor.")
    parser.add_argument("--settings", required=True, help="Path to settings.toml")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run the wake-up steps even when the market is closed",
    )
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.settings)
    except Exception:
        logging.basicConfig(
            level=logging.INFO,
            stream=sys.stderr,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        logger.exception("cannot load monitor settings")
        return 1

    _configure_logging(_data_dir(settings))
    try:
        return run_monitor(args.settings, force=args.force)
    except Exception:
        logger.exception("monitor run failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
