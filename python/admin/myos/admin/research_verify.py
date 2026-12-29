"""Repeatable guest checks for the research benchmarks and service alerts."""

import subprocess
import sqlite3
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from myos.admin import ai_monitor, cpu_policy, dataset, forecast, memory_policy


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_fault(service, code, count):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            report = ai_monitor.read_state().get("health") or {}
        except FileNotFoundError:
            report = {}
        for alert in report.get("alerts", []):
            event = alert["evidence"]
            if (alert["code"] == code and event.get("service") == service
                    and event["failures_in_10_minutes"] >= count
                    and event["last_event"]["status"] == "exit code 42"):
                return alert
        time.sleep(1)
    raise RuntimeError(f"No {code} alert with exit code 42 for {service}")


def fault_checks(check):
    name = f"research-check-{uuid4().hex[:10]}"
    config = Path("/etc/myos/services") / f"{name}.toml"

    def init(*args):
        return subprocess.run(["initctl", *args], capture_output=True, text=True,
                              check=True, timeout=10)

    def single():
        init("reload")
        return wait_fault(name, "service_failure", 1)

    def recurring():
        init("start", name)
        return wait_fault(name, "recurring_service_failure", 2)

    with config.open("x") as stream:
        stream.write('description = "Temporary research verification worker"\n'
                     'type = "oneshot"\nenabled = true\nrestart = "never"\n'
                     'exec = ["/bin/sh", "-c", "exit 42"]\n')
    try:
        if check("Single service failure", single):
            check("Recurring service failure", recurring)
    finally:
        config.unlink()
        check("Remove temporary service", lambda: {"initctl": init("reload").stdout.strip()})


def verify():
    results = []

    def check(name, action):
        try:
            evidence = action()
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
            results.append({"check": name, "passed": False, "error": str(error)})
            return False
        results.append({"check": name, "passed": True, "evidence": evidence})
        return True

    interval = 0.25
    with tempfile.TemporaryDirectory(prefix="research-verify-", dir="/root") as tmp:
        directory = Path(tmp)
        db = directory / "telemetry.db"
        model = None

        def train():
            nonlocal model
            dataset.collect(db, samples=6, interval=interval, runs=3, memory_mib=16)
            examples = dataset.export(db, directory / "samples.csv", "csv")
            model, metrics = forecast.train(db, directory / "models", "portable", "linear")
            return {"exported_examples": examples, "model": metrics["selected"],
                    "held_out_errors": metrics["test"]}

        def cpu():
            report = cpu_policy.benchmark(model, seconds=2, interval=interval,
                                          threshold=0, nice=5, repeats=2)
            trials = report["trials"]
            require(len(trials) == 4, "Expected two baseline and two assisted trials")
            for row in trials:
                group = row["workers"]
                expected = 5 if row["mode"] == "assisted" else 0
                require(group["background"]["nice"] - group["foreground"]["nice"] == expected
                        and all(worker["priority_error"] is None for worker in group.values()),
                        "Background priority did not match the selected policy")
                require(all(worker["units"] > 0 for worker in group.values()),
                        "CPU worker made no progress")
            return {"pairs": report["comparisons"],
                    "background_nice": [row["workers"]["background"]["nice"] for row in trials]}

        def memory():
            report = memory_policy.benchmark(model, interval=interval, memory_mib=32,
                                             cap_mib=8, threshold=0, repeats=2)
            trials = report["trials"]
            require(len(trials) == 4, "Expected two baseline and two assisted trials")
            for row in trials:
                assisted = row["mode"] == "assisted"
                require(row["cap_applied"] == assisted
                        and row["allocated_mib"] == (8 if assisted else 32)
                        and row["deferred_mib"] == (24 if assisted else 0),
                        "Memory allocation did not match the selected policy")
            return [{key: row[key] for key in ("pair", "mode", "allocated_mib",
                                               "deferred_mib", "worker_rss_kib")} for row in trials]

        if check("Collect, export and train", train):
            check("CPU benchmark", cpu)
            check("Memory benchmark", memory)
        try:
            fault_checks(check)
        except OSError as error:
            results.append({"check": "Fault verification setup", "passed": False,
                            "error": str(error)})

    return {"passed": all(row["passed"] for row in results), "checks": results}
