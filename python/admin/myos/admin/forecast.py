"""Train, compare and run portable one-step resource forecasts."""

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import resource
from statistics import fmean, linear_regression
import struct
import tempfile
import time
import uuid

from myos.admin.dataset import FEATURES, examples

SCHEMA = 1


def tree_payload(estimator):
    tree = estimator.tree_
    return [[int(left), int(right), int(feature), float(threshold), float(value[0, 0])]
            for left, right, feature, threshold, value in
            zip(tree.children_left, tree.children_right, tree.feature, tree.threshold,
                tree.value)]


def tree_predict(nodes, values):
    index = 0
    for _ in nodes:
        left, right, feature, threshold, value = nodes[index]
        if left == right == -1:
            return value
        index = left if values[feature] <= threshold else right
    raise ValueError("invalid decision tree")


def predict(model, features):
    if model["kind"] == "persistence":
        return list(features)
    result = []
    if model["kind"] in ("forest", "boosting"):
        features = [struct.unpack("f", struct.pack("f", value))[0] for value in features]
    for index, parameters in enumerate(model["outputs"]):
        if model["kind"] == "linear":
            value = parameters["intercept"] + sum(
                coefficient * feature for coefficient, feature in
                zip(parameters["coefficients"], features, strict=True))
        elif model["kind"] == "forest":
            value = fmean(tree_predict(tree, features) for tree in parameters["trees"])
        elif model["kind"] == "boosting":
            value = parameters["initial"] + parameters["rate"] * sum(
                tree_predict(tree, features) for tree in parameters["trees"])
        else:
            raise ValueError("unsupported forecast model")
        if not math.isfinite(value):
            raise ValueError("nonfinite forecast")
        result.append(min(100, max(0, value)) if index < 2 else max(0, value))
    if len(result) != len(FEATURES):
        raise ValueError("unexpected forecast output count")
    return result


def candidates(rows, engine):
    x = [row["features"] for row in rows]
    y = list(zip(*(row["target"] for row in rows)))
    models = {"persistence": {"kind": "persistence"}}
    if engine == "portable":
        outputs = []
        for index, target in enumerate(y):
            feature = [row[index] for row in x]
            slope, intercept = (linear_regression(feature, target)
                                if min(feature) < max(feature) else (0, fmean(target)))
            coefficients = [0] * len(FEATURES)
            coefficients[index] = slope
            outputs.append({"intercept": intercept, "coefficients": coefficients})
        models["linear"] = {"kind": "linear", "outputs": outputs}
        return models

    from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
    from sklearn.linear_model import LinearRegression

    for kind in ("linear", "forest", "boosting"):
        outputs = []
        for target in y:
            if kind == "linear":
                fitted = LinearRegression().fit(x, target)
                params = {"intercept": float(fitted.intercept_),
                          "coefficients": fitted.coef_.tolist()}
            elif kind == "forest":
                fitted = RandomForestRegressor(n_estimators=24, max_depth=5,
                                               random_state=42, n_jobs=1).fit(x, target)
                params = {"trees": [tree_payload(tree) for tree in fitted.estimators_]}
            else:
                fitted = GradientBoostingRegressor(n_estimators=32, max_depth=3,
                                                   random_state=42).fit(x, target)
                params = {"initial": float(fitted.init_.constant_[0, 0]),
                          "rate": fitted.learning_rate,
                          "trees": [tree_payload(row[0]) for row in fitted.estimators_]}
            outputs.append(params)
        models[kind] = {"kind": kind, "outputs": outputs}
    return models


def evaluate(model, rows):
    errors = [[] for _ in FEATURES]
    for row in rows:
        for residuals, prediction, observed in zip(
                errors, predict(model, row["features"]), row["target"], strict=True):
            residuals.append(abs(prediction - observed))
    metrics = {key: {"mae": fmean(values),
                     "rmse": math.sqrt(fmean(value ** 2 for value in values))}
               for key, values in zip(FEATURES, errors)}
    return metrics, [sorted(values)[math.ceil(0.9 * len(values)) - 1]
                     for values in errors]


def train(database, directory, engine, selection="auto"):
    start = time.monotonic()
    cpu_start = time.process_time()
    groups = {split: [] for split in ("train", "validation", "test")}
    for row in examples(database):
        groups[row["split"]].append(row)
    if any(not rows for rows in groups.values()):
        raise ValueError("each split needs complete sample pairs")
    intervals = {row["interval"] for rows in groups.values() for row in rows}
    if len(intervals) != 1:
        raise ValueError("train on runs collected at a single sampling interval")
    models = candidates(groups["train"], engine)
    scales = [max(1, max(target) - min(target))
              for target in zip(*(row["target"] for row in groups["train"]))]
    validation = {name: evaluate(model, groups["validation"])
                  for name, model in models.items()}
    best = min(validation, key=lambda name: sum(
        validation[name][0][key]["rmse"] / scale
        for key, scale in zip(FEATURES, scales)))
    if selection != "auto" and selection not in models:
        raise ValueError(f"{selection} requires the sklearn engine")
    selected = best if selection == "auto" else selection
    version = uuid.uuid4().hex
    artifact = {
        "schema": SCHEMA, "version": version, "engine": engine,
        "created": datetime.now(timezone.utc).isoformat(), "features": list(FEATURES),
        "interval_seconds": intervals.pop(), "selected": selected, "model": models[selected],
        "best_validation_model": best,
        "validation_abs_error_p90": validation[selected][1],
        "validation": {name: score[0] for name, score in validation.items()},
        "test": {name: evaluate(model, groups["test"])[0] for name, model in models.items()},
        "examples": {key: len(rows) for key, rows in groups.items()},
        "training_cpu_seconds": time.process_time() - cpu_start,
        "training_wall_seconds": time.monotonic() - start,
        "process_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    }
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{version}.json"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(artifact, stream, allow_nan=False)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path, {key: value for key, value in artifact.items() if key != "model"}


def infer(path, features, interval):
    start = time.monotonic()
    cpu_start = time.process_time()
    fallback = {"prediction": dict(zip(FEATURES, features)), "version": None,
                "model": "persistence", "validation_abs_error_p90": None}
    try:
        artifact = json.loads(path.read_text())
        if artifact["schema"] != SCHEMA or artifact["features"] != list(FEATURES):
            raise ValueError("incompatible model schema")
        if not math.isclose(artifact["interval_seconds"], interval, rel_tol=0.10):
            raise ValueError("live interval differs from training interval")
        errors = artifact["validation_abs_error_p90"]
        if len(errors) != len(FEATURES) or not all(
                math.isfinite(error) and error >= 0 for error in errors):
            raise ValueError("invalid validation residuals")
        result = {"prediction": dict(zip(FEATURES, predict(artifact["model"], features))),
                  "version": artifact["version"], "model": artifact["selected"],
                  "validation_abs_error_p90": dict(zip(FEATURES, errors))}
    except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError) as error:
        result = {**fallback, "fallback_reason": str(error)}
    result["pressure_flags"] = {
        "cpu": result["prediction"]["cpu_percent"] >= 75,
        "memory": result["prediction"]["memory_percent"] >= 90,
    }
    result["inference_cpu_seconds"] = time.process_time() - cpu_start
    result["process_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result["inference_wall_seconds"] = time.monotonic() - start
    return result
