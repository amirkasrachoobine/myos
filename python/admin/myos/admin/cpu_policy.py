"""Compare Linux scheduling with a forecast-guided background priority."""

import multiprocessing as mp
import os
import time

from myos.admin.dataset import vector
from myos.admin.forecast import infer
from myos.admin.telemetry import Telemetry


def work_until(deadline):
    count = 0
    while time.monotonic() < deadline:
        sum(range(2000))
        count += 1
    return count


def worker(connection, core, background, start, measure, warm_end, measure_end):
    os.sched_setaffinity(0, {core})
    connection.send("ready")
    if not start.wait(20):
        return
    cpu_start = time.process_time()
    wall_start = time.monotonic()
    work_until(warm_end.value)
    utilization = 100 * (time.process_time() - cpu_start) / max(
        time.monotonic() - wall_start, 0.001)
    connection.send(utilization)
    if not connection.poll(15):
        return
    penalty = connection.recv()
    error = None
    if background and penalty:
        try:
            os.nice(penalty)
        except OSError as failure:
            error = str(failure)
    connection.send((os.nice(0), error))
    if not measure.wait(15):
        return
    cpu_start = time.process_time()
    units = work_until(measure_end.value)
    connection.send({"units": units, "cpu_seconds": time.process_time() - cpu_start})


def receive(connection, timeout):
    if not connection.poll(timeout):
        raise RuntimeError("CPU benchmark worker did not respond")
    return connection.recv()


def decision(mode, forecast, utilization, threshold, nice):
    if mode == "baseline":
        return 0, "conventional scheduling"
    if forecast is None or forecast["version"] is None:
        return 0, "forecast unavailable"
    if forecast["model"] == "persistence":
        return 0, "persistence selected during validation"
    if utilization < 25:
        return 0, "background worker below CPU-intensive threshold"
    if forecast["prediction"]["cpu_percent"] < threshold:
        return 0, "predicted CPU below overload threshold"
    return nice, "predicted overload and CPU-intensive background worker"


def trial(mode, model, core, seconds, interval, threshold, nice):
    start, measure = mp.Event(), mp.Event()
    warm_end, measure_end = mp.Value("d"), mp.Value("d")
    workers = []
    try:
        for name in ("foreground", "background"):
            parent, child = mp.Pipe()
            process = mp.Process(target=worker, args=(
                child, core, name == "background", start, measure, warm_end, measure_end))
            process.start()
            child.close()
            workers.append((name, parent, process))
        for _, parent, _ in workers:
            receive(parent, 5)
        telemetry = Telemetry()
        telemetry.sample()
        warm_end.value = time.monotonic() + interval
        start.set()
        utilization = {name: receive(parent, interval + 5)
                       for name, parent, _ in workers}
        values = vector(telemetry.sample())
        forecast = infer(model, values, interval) if values is not None else None
        penalty, reason = decision(mode, forecast, utilization["background"], threshold, nice)
        for name, parent, _ in workers:
            parent.send(penalty if name == "background" else 0)
        priorities = {name: receive(parent, 5) for name, parent, _ in workers}
        if priorities["background"][1]:
            reason = "priority change failed; conventional scheduling preserved"
        measure_end.value = time.monotonic() + seconds
        measure.set()
        results = {name: receive(parent, seconds + 5) for name, parent, _ in workers}
        return {"mode": mode, "reason": reason, "forecast": forecast,
                "warmup_cpu_percent": utilization,
                "background_cpu_intensive": utilization["background"] >= 25,
                "requested_background_nice_increment": penalty,
                "workers": {name: {**result, "nice": priorities[name][0],
                                   "priority_error": priorities[name][1],
                                   "units_per_second": result["units"] / seconds}
                            for name, result in results.items()}}
    finally:
        for _, parent, process in workers:
            parent.close()
            process.join(0.1)
            if process.is_alive():
                process.terminate()
                process.join()


def benchmark(model, seconds, interval, threshold, nice, repeats):
    if not 0.5 <= seconds <= 30 or not 0.25 <= interval <= 10:
        raise ValueError("benchmark needs 0.5–30 second trials and a 0.25–10 second warmup")
    if not 0 <= threshold <= 100 or not 1 <= nice <= 15 or not 1 <= repeats <= 10:
        raise ValueError("threshold must be 0–100, nice 1–15 and repeats 1–10")
    core = min(os.sched_getaffinity(0))
    results = []
    for index in range(repeats):
        modes = ("baseline", "assisted") if index % 2 == 0 else ("assisted", "baseline")
        for mode in modes:
            results.append({"pair": index + 1, **trial(
                mode, model, core, seconds, interval, threshold, nice)})
    comparisons = []
    for index in range(0, len(results), 2):
        pair = {result["mode"]: result["workers"] for result in results[index:index + 2]}
        comparison = {"pair": results[index]["pair"]}
        for worker in ("foreground", "background"):
            baseline = pair["baseline"][worker]["units_per_second"]
            assisted = pair["assisted"][worker]["units_per_second"]
            comparison[worker + "_change_percent"] = (
                100 * (assisted - baseline) / baseline if baseline else None)
        baseline = sum(worker["units_per_second"] for worker in pair["baseline"].values())
        assisted = sum(worker["units_per_second"] for worker in pair["assisted"].values())
        comparison["total_change_percent"] = (
            100 * (assisted - baseline) / baseline if baseline else None)
        comparisons.append(comparison)
    return {"cpu_core": core, "seconds_per_trial": seconds, "overload_threshold": threshold,
            "comparisons": comparisons, "trials": results}
