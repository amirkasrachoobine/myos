"""Opt-in, bounded forecast-guided priority for an owned demo worker."""

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

from myos.admin import ai_monitor, cpu_policy, dataset, forecast
from myos.admin.telemetry import Telemetry

STATE = ai_monitor.STATE / "live-cpu"
WORK = "from myos.admin.cpu_policy import work_until; import sys; work_until(float(sys.argv[1]))"


def read_status():
    try:
        return json.loads((STATE / "status.json").read_text())
    except FileNotFoundError:
        return None


def override():
    (STATE / "override").touch()
    return {"override_requested": True}


def run(model, interval, threshold, seconds, nice):
    if not 0.25 <= interval <= 10 or not 0 <= threshold <= 100:
        raise ValueError("use an interval of 0.25–10 seconds and a threshold of 0–100%")
    if not 5 <= seconds <= 600 or seconds < 2 * interval or not 1 <= nice <= 10:
        raise ValueError("use 5–600 seconds (at least two intervals) and a nice increment of 1–10")
    ai_monitor.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.mkdir(mode=0o700, exist_ok=True)
    info = STATE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("live CPU state directory must be private and owned by the controller")
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return session(model, interval, threshold, seconds, nice)


def session(model, interval, threshold, seconds, nice):
    marker = STATE / "override"
    marker.unlink(missing_ok=True)
    events = []
    report = {"active": True, "interval_seconds": interval, "threshold": threshold,
              "forecast": None, "reason": "Collecting first sample", "events": events}
    worker = None
    baseline = current = None
    stopped = False

    def stop(_signum, _frame):
        nonlocal stopped
        stopped = True

    def publish():
        report["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        report["nice"] = current
        temporary = STATE / "status.tmp"
        temporary.write_text(json.dumps(report, allow_nan=False))
        temporary.replace(STATE / "status.json")

    def set_nice(value):
        nonlocal current
        if current == value:
            return
        os.setpriority(os.PRIO_PROCESS, worker.pid, value)
        current = os.getpriority(os.PRIO_PROCESS, worker.pid)
        events.append({"nice": current, "reason": report["reason"]})
        del events[:-20]

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    telemetry = Telemetry()
    try:
        deadline = time.monotonic() + seconds
        worker = subprocess.Popen([sys.executable, "-c", WORK, str(deadline)])
        current = baseline = os.getpriority(os.PRIO_PROCESS, worker.pid)
        if baseline + nice > 19:
            raise ValueError("worker baseline nice is too high for the requested increment")
        telemetry.sample()
        publish()
        paused = False
        rollback_checked = False
        while not stopped and time.monotonic() + interval < deadline:
            time.sleep(interval)
            if stopped or worker.poll() is not None:
                break
            values = dataset.vector(telemetry.sample())
            prediction = forecast.infer(model, values, interval) if values is not None else None
            report["forecast"] = prediction
            paused = paused or marker.exists()
            increment, reason = cpu_policy.decision("assisted", prediction, 100, threshold, nice)
            if paused:
                increment, reason = 0, "Manual override (latched for this session)"
            if increment and not rollback_checked:
                # Reject policy activation if this guest cannot restore niceness.
                report["reason"] = "Checking priority rollback permission"
                set_nice(baseline + increment)
                set_nice(baseline)
                events.clear()
                rollback_checked = True
            report["reason"] = reason
            set_nice(baseline + increment)
            publish()
    finally:
        try:
            if worker is not None:
                try:
                    if worker.poll() is None and baseline is not None:
                        report["reason"] = "Session ended; restoring worker priority"
                        set_nice(baseline)
                finally:
                    if worker.poll() is None:
                        worker.kill()
                    worker.wait()
            report["reason"] = "Session ended; demo worker stopped"
        finally:
            report["active"] = False
            try:
                publish()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
    return report
