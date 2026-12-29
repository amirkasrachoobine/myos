"""Bounded, labelled workload collection and chronological dataset splits."""

import csv
from datetime import datetime, timezone
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from contextlib import closing

from myos.admin.telemetry import Telemetry

FEATURES = ("cpu_percent", "memory_percent", "disk_read_bytes_per_second",
            "disk_write_bytes_per_second")
SCENARIOS = ("normal", "cpu", "memory", "disk", "fault")


def vector(sample):
    values = [sample.get(key) for key in FEATURES]
    if all(type(value) in (float, int) and math.isfinite(value) and value >= 0
           for value in values):
        return values
    return None


def worker(scenario, memory_mib, scratch, ready):
    if scenario == "fault":
        ready.set()
        raise SystemExit(42)
    if scenario == "memory":
        memory = bytearray(memory_mib * 1024 * 1024)
        for page in range(0, len(memory), 4096):
            memory[page] = 1
    ready.set()
    if scenario in ("normal", "memory"):
        while True:
            time.sleep(1)
    if scenario == "cpu":
        while True:
            sum(range(10000))
    with open(scratch, "wb", buffering=0) as stream:
        block = bytes(256 * 1024)
        while True:
            stream.seek(0)
            stream.write(block)
            os.fsync(stream.fileno())
            time.sleep(0.02)


def collect(path, samples, interval, runs, memory_mib):
    if not 4 <= samples <= 600 or not 0.25 <= interval <= 10:
        raise ValueError("use 4–600 samples per run and a 0.25–10 second interval")
    if not 3 <= runs <= 30 or not 1 <= memory_mib <= 128:
        raise ValueError("use 3–30 runs per scenario and 1–128 MiB")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, tempfile.TemporaryDirectory(
            dir=path.parent) as scratch:
        db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY, scenario TEXT NOT NULL, started TEXT NOT NULL,
                interval REAL NOT NULL, memory_mib INTEGER NOT NULL, worker_exit INTEGER
            );
            CREATE TABLE IF NOT EXISTS samples (
                run_id INTEGER NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL,
                payload TEXT NOT NULL, PRIMARY KEY (run_id, seq)
            );
        """)
        for _ in range(runs):
            for scenario in SCENARIOS:
                ready = mp.Event()
                process = mp.Process(target=worker, args=(
                    scenario, memory_mib, Path(scratch) / "disk.bin", ready))
                process.start()
                try:
                    if not ready.wait(5):
                        raise RuntimeError(f"{scenario} worker failed to initialize")
                    if scenario == "fault":
                        process.join(2)
                        if process.exitcode != 42:
                            raise RuntimeError("expected fault worker exit code 42")
                    telemetry = Telemetry()
                    telemetry.sample()
                    rows = []
                    started = datetime.now(timezone.utc).isoformat()
                    for seq in range(samples):
                        time.sleep(interval)
                        if scenario != "fault" and not process.is_alive():
                            raise RuntimeError(f"{scenario} worker exited unexpectedly")
                        rows.append((seq, json.dumps(telemetry.sample(), allow_nan=False)))
                    with db:
                        run = db.execute("INSERT INTO runs VALUES (NULL, ?, ?, ?, ?, ?)",
                                         (scenario, started, interval, memory_mib,
                                          process.exitcode)).lastrowid
                        db.executemany("INSERT INTO samples VALUES (?, ?, ?)",
                                       [(run, seq, row) for seq, row in rows])
                finally:
                    if process.is_alive():
                        process.terminate()
                    process.join()


def examples(path):
    """Pair consecutive complete samples within each run and split whole runs."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""
            SELECT r.id, r.scenario, r.started, r.interval, r.worker_exit,
                   s.seq, s.payload FROM runs r JOIN samples s ON r.id = s.run_id
            ORDER BY r.id, s.seq
        """).fetchall()
    assignments = {}
    for scenario in SCENARIOS:
        runs = list(dict.fromkeys(row[0] for row in rows if row[1] == scenario))
        if len(runs) < 3:
            raise ValueError(f"{scenario} needs at least three recorded runs")
        held_out = max(1, len(runs) // 5)
        for index, run in enumerate(runs):
            remaining = len(runs) - index
            assignments[run] = ("test" if remaining <= held_out else
                                "validation" if remaining <= 2 * held_out else "train")
    previous = None
    for row in rows:
        run, label, started, interval, exit_code, seq, payload = row
        current = vector(json.loads(payload))
        if previous is not None and previous[:2] == (run, seq - 1) and current is not None:
            yield {"run": run, "scenario": label, "started": started, "seq": seq - 1,
                   "interval": interval, "worker_exit": exit_code,
                   "split": assignments[run], "features": previous[2], "target": current}
        previous = (run, seq, current) if current is not None else None


def export(path, destination, format_name):
    data = list(examples(path))
    if not data:
        raise ValueError("no complete sample pairs to export")
    if path.resolve() == destination.resolve():
        raise ValueError("choose an export path distinct from the database")
    with destination.open("w", newline="") as stream:
        if format_name == "json":
            json.dump({"feature_names": FEATURES, "examples": data}, stream, allow_nan=False)
            stream.write("\n")
        else:
            metadata = tuple(key for key in data[0] if key not in ("features", "target"))
            writer = csv.writer(stream)
            writer.writerow([*metadata, *FEATURES, *(f"next_{key}" for key in FEATURES)])
            for row in data:
                writer.writerow([*(row[key] for key in metadata),
                                 *row["features"], *row["target"]])
    return len(data)
