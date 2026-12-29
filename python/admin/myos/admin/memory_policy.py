"""Compare baseline and forecast-guided limits on an owned memory worker."""

import select
import subprocess
import sys
import time

from myos.admin import dataset, forecast
from myos.admin.telemetry import Telemetry

ALLOCATE = """
import sys
import time
memory = bytearray(int(sys.argv[1]) * 1024 * 1024)
for page in range(0, len(memory), 4096):
    memory[page] = 1
print('ready', flush=True)
time.sleep(10)
"""


def benchmark(model, interval, memory_mib, cap_mib, threshold, repeats):
    if not 0.25 <= interval <= 10 or not 1 <= cap_mib < memory_mib <= 128:
        raise ValueError("use a 0.25–10 second interval and 1 <= cap < demand <= 128 MiB")
    if not 0 <= threshold <= 100 or not 1 <= repeats <= 10:
        raise ValueError("threshold must be 0–100 and repeats 1–10")
    trials = []
    for index in range(repeats):
        modes = ("baseline", "assisted") if index % 2 == 0 else ("assisted", "baseline")
        for mode in modes:
            telemetry = Telemetry()
            telemetry.sample()
            time.sleep(interval)
            before = telemetry.sample()
            values = dataset.vector(before)
            prediction = forecast.infer(model, values, interval) if values is not None else None
            assisted = (mode == "assisted" and prediction and prediction["version"] is not None
                        and prediction["model"] != "persistence"
                        and prediction["prediction"]["memory_percent"] >= threshold)
            scheduled = cap_mib if assisted else memory_mib
            available = before["memory_total_bytes"] - before["memory_used_bytes"] if (
                before["memory_total_bytes"] is not None
                and before["memory_used_bytes"] is not None) else 0
            # Keep enough free RAM for the host and refuse the experiment on a tight system.
            if available < (scheduled + 128) * 1024 * 1024:
                raise ValueError("insufficient available memory for the requested trial")
            with subprocess.Popen([sys.executable, "-c", ALLOCATE, str(scheduled)],
                                  stdout=subprocess.PIPE, text=True) as worker:
                try:
                    ready, _, _ = select.select([worker.stdout], [], [], 5)
                    if not ready or worker.stdout.readline().strip() != "ready":
                        raise RuntimeError("memory worker did not finish allocating")
                    during = telemetry.sample()
                    rss = Telemetry.process_memory(worker.pid)
                finally:
                    worker.terminate()
            trials.append({"pair": index + 1, "mode": mode, "cap_applied": bool(assisted),
                           "requested_mib": memory_mib, "allocated_mib": scheduled,
                           "deferred_mib": memory_mib - scheduled, "worker_rss_kib": rss,
                           "system_memory_before_percent": before["memory_percent"],
                           "system_memory_during_percent": during["memory_percent"],
                           "swap_during_percent": during["swap_percent"], "forecast": prediction})
    return {"memory_threshold_percent": threshold, "trials": trials}
