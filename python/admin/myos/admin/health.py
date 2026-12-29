"""Resource pressure, anomaly detection, and evidence for MyOS health reports."""

from collections import Counter
from datetime import datetime
import math
import re
from statistics import median

from myos.admin import dataset

# Scale floors keep quiet workloads from treating tiny measurement changes as faults.
FLOORS = (2, 1, 128 * 1024, 128 * 1024)
MIN_BASELINE = 8
ANOMALY_THRESHOLD = 6
SERVICE_EXIT = re.compile(
    r"^(\S+) (?:failed: |exited: |exited \()(exit code [1-9]\d*|killed by signal \d+)"
)


def fit_feature(values, floor):
    center = median(values)
    scale = max(floor, 1.4826 * median(abs(value - center) for value in values))
    return center, scale


def fit(rows):
    return [fit_feature(column, floor) for column, floor in zip(zip(*rows), FLOORS)]


def score(values, model):
    return {name: abs(value - center) / scale
            for name, value, (center, scale) in zip(dataset.FEATURES, values, model)}


def evaluate(path, algorithm):
    """Fit normal training runs and measure load shift on untouched test runs."""
    examples = list(dataset.examples(path))
    train = [row["features"] for row in examples
             if row["split"] == "train" and row["scenario"] == "normal"]
    test = [row for row in examples if row["split"] == "test"
            and row["scenario"] != "fault"]
    if len(train) < 3 or not test:
        raise ValueError("collect more complete normal training and test samples")
    if algorithm == "robust":
        model = fit(train)
        predictions = [max(score(row["features"], model).values()) >= ANOMALY_THRESHOLD
                       for row in test]
    else:
        from sklearn.ensemble import IsolationForest
        from sklearn.neighbors import LocalOutlierFactor
        from sklearn.preprocessing import RobustScaler
        from sklearn.svm import OneClassSVM

        scaler = RobustScaler().fit(train)
        model = {
            "isolation-forest": IsolationForest(random_state=0),
            "one-class-svm": OneClassSVM(nu=0.1),
            "local-outlier-factor": LocalOutlierFactor(
                novelty=True, n_neighbors=min(20, len(train) - 1)),
        }[algorithm].fit(scaler.transform(train))
        predictions = model.predict(scaler.transform([row["features"] for row in test])) == -1
    counts = Counter()
    scenarios = Counter()
    detected = Counter()
    for row, prediction in zip(test, predictions):
        label = row["scenario"]
        positive = label != "normal"
        scenarios[label] += 1
        detected[label] += int(prediction)
        counts[("true_" if prediction == positive else "false_") +
               ("positive" if prediction else "negative")] += 1
    tp, fp, fn = (counts[key] for key in ("true_positive", "false_positive", "false_negative"))
    return {"algorithm": algorithm, "training_samples": len(train), "test_samples": len(test),
            "confusion": {key: counts[key] for key in
                          ("true_positive", "false_positive", "true_negative", "false_negative")},
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None,
            "by_scenario": {key: {"samples": scenarios[key], "alerts": detected[key]}
                            for key in scenarios}}


def top_io(previous, current, elapsed):
    ranked = []
    for identity in current.keys() & previous.keys():
        name, read, written = current[identity]
        _, old_read, old_written = previous[identity]
        if read >= old_read and written >= old_written and read + written > old_read + old_written:
            ranked.append({"pid": identity[0], "name": name,
                           "read_bytes_per_second": round((read - old_read) / elapsed, 2),
                           "write_bytes_per_second": round((written - old_written) / elapsed, 2)})
    return sorted(ranked, key=lambda row: (-row["read_bytes_per_second"]
                                          - row["write_bytes_per_second"], row["pid"]))[:5]


def filesystem_percent(sample):
    filesystem = sample.get("root_filesystem") or {}
    used = filesystem.get("used_bytes")
    available = filesystem.get("available_bytes")
    if used is not None and available is not None and used + available:
        return 100 * used / (used + available)
    return None


def trend(samples, measure, threshold):
    points = [(datetime.fromisoformat(sample["timestamp"]).timestamp(), measure(sample))
              for sample in samples]
    if len(points) < 6 or any(value is None for _, value in points):
        return None
    times, values = zip(*points)
    if times[-1] - times[0] < 15 or any(b <= a for a, b in zip(times, times[1:])):
        return None
    x = [time - times[0] for time in times]
    mean_x, mean_y = sum(x) / len(x), sum(values) / len(values)
    slope = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, values)) / sum(
        (a - mean_x) ** 2 for a in x)
    variation = sum((value - mean_y) ** 2 for value in values)
    residual = sum((value - (mean_y + slope * (a - mean_x))) ** 2
                   for a, value in zip(x, values))
    if not variation or slope <= 0 or 1 - residual / variation < 0.8:
        return None
    eta = (threshold - values[-1]) / slope
    if 0 < eta <= 3600:
        return {"seconds_to_threshold": round(eta), "threshold_percent": threshold,
                "observed_change_percent": round(values[-1] - values[0], 2)}
    return None


def supervisor_failures():
    try:
        from myos.bus import BusError, Client
        from myos.log.v1 import log_pb2
    except ImportError as error:
        return [], str(error)

    try:
        with Client(timeout=0.5) as bus:
            reply = bus.call("log", "Query", log_pb2.QueryRequest(tag="init", limit=100),
                             log_pb2.QueryReply)
    except (BusError, OSError) as error:
        return [], str(error)
    return [{"service": match[1], "status": match[2], "seq": entry.seq,
             "time_us": entry.time_us, "message": entry.message}
            for entry in reply.entries if entry.source == "service" and entry.uid == 0 and entry.pid == 1
            and (match := SERVICE_EXIT.match(entry.message))], None


def assess(samples, failures, log_error=None):
    latest = samples[-1]
    alerts = []

    def add(code, evidence, recommendation):
        alerts.append({"code": code, "evidence": evidence, "recommendation": recommendation})

    # Keep trend windows within the current boot and use consecutive readings.
    window = []
    for sample in reversed(samples[-30:]):
        if window and (sample.get("uptime_seconds") is None
                       or window[-1].get("uptime_seconds") is None
                       or sample["uptime_seconds"] >= window[-1]["uptime_seconds"]):
            break
        window.append(sample)
    window.reverse()
    for name, measure, threshold, advice in (
        ("memory", lambda sample: sample.get("memory_percent"), 90,
         "Inspect memory-heavy processes and defer background allocations."),
        ("storage", filesystem_percent, 90,
         "Review large files on the root volume and plan capacity or cleanup."),
    ):
        value = measure(latest)
        if value is not None and value >= threshold:
            evidence = {"percent": round(value, 2), "threshold_percent": threshold}
            if name == "memory":
                evidence["swap_percent"] = latest.get("swap_percent")
                evidence["top_memory_processes"] = latest.get("top_memory_processes", [])
            add(name + "_pressure", evidence, advice)
        else:
            projection = trend(window, measure, threshold)
            if projection:
                add(name + "_trend", projection, advice)

    io_pressure = latest.get("io_pressure_percent")
    if io_pressure is not None and io_pressure >= 10:
        add("io_pressure", {"some_avg10_percent": io_pressure,
                            "read_bytes_per_second": latest.get("disk_read_bytes_per_second"),
                            "write_bytes_per_second": latest.get("disk_write_bytes_per_second"),
                            "top_io_processes": latest.get("top_io_processes", [])},
            "Inspect I/O-heavy jobs and stagger competing transfers.")

    scores = {}
    baseline_counts = {}
    for key, floor in zip(dataset.FEATURES, FLOORS):
        value = latest.get(key)
        baseline = [sample[key] for sample in window[:-1]
                    if isinstance(sample.get(key), (int, float)) and math.isfinite(sample[key])]
        baseline_counts[key] = len(baseline)
        if isinstance(value, (int, float)) and math.isfinite(value) and len(baseline) >= MIN_BASELINE:
            center, scale = fit_feature(baseline, floor)
            scores[key] = abs(value - center) / scale
    high = {key: round(value, 2) for key, value in scores.items() if value >= ANOMALY_THRESHOLD}
    if high:
        add("resource_anomaly", high, "Compare the flagged metrics with the current workload.")

    cutoff = int(datetime.fromisoformat(latest["timestamp"]).timestamp() * 1_000_000)
    recent = [failure for failure in failures if 0 <= cutoff - failure["time_us"] <= 600_000_000]
    resource_alerts = [row["code"] for row in alerts
                       if row["code"] in ("memory_pressure", "io_pressure")]
    for service, count in Counter(row["service"] for row in recent).items():
        events = [row for row in recent if row["service"] == service]
        last = events[-1]
        near_latest_sample = cutoff - last["time_us"] <= 15_000_000
        add("recurring_service_failure" if count >= 2 else "service_failure",
            {"service": service, "failures_in_10_minutes": count, "last_event": last,
             "nearby_resource_alerts": resource_alerts if near_latest_sample else []},
            "Inspect this service's logs and exit status before changing its configuration.")
    return {"timestamp": latest["timestamp"], "alerts": alerts,
            "resources": {"memory_percent": latest.get("memory_percent"),
                          "swap_percent": latest.get("swap_percent"),
                          "root_filesystem_percent": filesystem_percent(latest),
                          "io_pressure_percent": io_pressure,
                          "top_io_processes": latest.get("top_io_processes", [])},
            "anomaly_baseline_samples": baseline_counts,
            "anomaly_scores": scores, "log_error": log_error, "fault_history": failures}
