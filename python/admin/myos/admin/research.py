"""MyOS dataset collection, forecast training and resource benchmarks and health diagnostics."""

import argparse
import base64
import json
from pathlib import Path
import sqlite3
import sys
import time

from myos.admin import ai_monitor, cpu_policy, dataset, forecast, health, live_cpu, memory_policy
from myos.admin.telemetry import Telemetry

STATE = Path("/var/lib/myos/research")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=STATE / "telemetry.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="record normal and stressed workload runs")
    collect.add_argument("--samples", type=int, default=16)
    collect.add_argument("--interval", type=float, default=1)
    collect.add_argument("--runs", type=int, default=3)
    collect.add_argument("--memory-mib", type=int, default=32)
    export = commands.add_parser("export", help="export labelled, split sample pairs")
    export.add_argument("destination", type=Path)
    export.add_argument("--format", choices=("csv", "json"), required=True)
    train = commands.add_parser("train", help="train and evaluate one-step forecasts")
    train.add_argument("--engine", choices=("portable", "sklearn"), default="portable")
    train.add_argument("--select", choices=("auto", "linear", "forest", "boosting"),
                       default="auto", help="save a specific model for a controlled experiment")
    train.add_argument("--models", type=Path, default=STATE / "models")
    predict = commands.add_parser("predict", help="sample live metrics and forecast the next interval")
    compare = commands.add_parser("cpu-benchmark", help="compare conventional and assisted scheduling")
    for command in (predict, compare):
        command.add_argument("model", type=Path)
        command.add_argument("--interval", type=float, default=1)
    compare.add_argument("--seconds", type=float, default=3)
    compare.add_argument("--threshold", type=float, default=75)
    compare.add_argument("--nice", type=int, default=5)
    compare.add_argument("--repeats", type=int, default=3)
    memory = commands.add_parser("memory-benchmark", help="compare forecast-guided allocation limits")
    memory.add_argument("model", type=Path)
    memory.add_argument("--interval", type=float, default=1)
    memory.add_argument("--memory-mib", type=int, default=32)
    memory.add_argument("--cap-mib", type=int, default=8)
    memory.add_argument("--threshold", type=float, default=90)
    memory.add_argument("--repeats", type=int, default=3)
    report = commands.add_parser("health", help="show health alerts and recent fault evidence")
    report.add_argument("--state-dir", type=Path, default=ai_monitor.STATE)
    detector = commands.add_parser("evaluate-anomaly", help="evaluate held-out workload detection")
    detector.add_argument("--algorithm", choices=("robust", "isolation-forest", "one-class-svm",
                                                  "local-outlier-factor"), default="robust")
    live = commands.add_parser("live-cpu", help="opt in to priority control of an owned demo worker")
    live.add_argument("model", type=Path)
    live.add_argument("--interval", type=float, default=1)
    live.add_argument("--threshold", type=float, default=75)
    live.add_argument("--seconds", type=float, default=60)
    live.add_argument("--nice", type=int, default=5)
    commands.add_parser("live-cpu-override", help="restore priority and disable the current demo policy")
    commands.add_parser("live-cpu-status", help="show the latest live CPU policy decision")
    verify = commands.add_parser("verify", help="run CPU, memory and service-fault verification")
    verify.add_argument("--serial", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    try:
        if args.command == "collect":
            dataset.collect(args.database, args.samples, args.interval, args.runs, args.memory_mib)
            result = {"database": str(args.database), "runs_added": args.runs * len(dataset.SCENARIOS)}
        elif args.command == "export":
            result = {"examples": dataset.export(args.database, args.destination, args.format)}
        elif args.command == "train":
            path, result = forecast.train(args.database, args.models, args.engine, args.select)
            result["artifact"] = str(path)
        elif args.command == "predict":
            if not 0.25 <= args.interval <= 10:
                raise ValueError("interval must be between 0.25 and 10 seconds")
            telemetry = Telemetry()
            telemetry.sample()
            time.sleep(args.interval)
            values = dataset.vector(telemetry.sample())
            if values is None:
                raise ValueError("live telemetry is incomplete")
            result = forecast.infer(args.model, values, args.interval)
        elif args.command == "memory-benchmark":
            result = memory_policy.benchmark(args.model, args.interval, args.memory_mib,
                                             args.cap_mib, args.threshold, args.repeats)
        elif args.command == "health":
            result = ai_monitor.read_state(args.state_dir).get("health")
            if result is None:
                raise ValueError("waiting for a health snapshot from ai-monitor")
        elif args.command == "verify":
            from myos.admin.research_verify import verify

            result = verify()
            if args.serial:
                encoded = base64.b64encode(json.dumps(result, allow_nan=False).encode()).decode()
                print(f"MYOS_RESEARCH_REPORT_BEGIN{encoded}MYOS_RESEARCH_REPORT_END")
            else:
                print(json.dumps(result, indent=2, allow_nan=False))
            return 0 if result["passed"] else 1
        elif args.command == "live-cpu":
            result = live_cpu.run(args.model, args.interval, args.threshold, args.seconds, args.nice)
        elif args.command == "live-cpu-override":
            result = live_cpu.override()
        elif args.command == "live-cpu-status":
            result = live_cpu.read_status() or {"active": False}
        elif args.command == "evaluate-anomaly":
            result = health.evaluate(args.database, args.algorithm)
        else:
            result = cpu_policy.benchmark(args.model, args.seconds, args.interval,
                                          args.threshold, args.nice, args.repeats)
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError, RuntimeError, ImportError, sqlite3.Error) as error:
        print(f"myos-research: {error}", file=sys.stderr)
        return 1
