from __future__ import annotations

import hashlib
import math
from typing import Any

import numpy as np

from artsearch.discovery.learning.config import LearningConfig
from artsearch.discovery.learning.store import LearningStore, encode, now


FEATURE_VERSION = "acquisition-context-v1"
FEATURE_NAMES = (
    "bias",
    "expand",
    "depth",
    "revisit",
    "corpus_count",
    "corpus_count_known",
    "creator_score",
    "creator_score_known",
    "art_rate",
    "art_rate_known",
    "accept_rate",
    "accept_rate_known",
    "source_reliability",
    "source_reliability_known",
    "sampled_media",
    "sampled_media_known",
)


def features(action: dict[str, Any], node: dict[str, Any]) -> list[float]:
    """Only pre-action evidence; missing signals have an explicit missingness bit."""
    values = [
        1.0,
        float(action["kind"] == "expand"),
        min(action.get("depth", 0), 20) / 20,
        float(action.get("revisit", False)),
    ]
    components = node.get("score_components") or {}
    for name in (
        "corpus_count",
        "creator_score",
        "art_rate",
        "accept_rate",
        "source_reliability",
        "sampled_media",
    ):
        value = components.get("art_relevance" if name == "art_rate" else name, node.get(name))
        known = value is not None and math.isfinite(float(value))
        number = float(value) if known else 0.0
        if name in {"corpus_count", "sampled_media"}:
            number = math.log1p(max(0, number)) / math.log1p(1000)
        values.extend([min(1.0, max(0.0, number)), float(known)])
    return values


def predict(artifact: dict[str, Any] | None, vector: list[float]) -> float | None:
    if artifact is None:
        return None
    validate_artifact(artifact)
    return float(np.clip(np.dot(vector, artifact["weights"]), 0, 1))


def validate_artifact(artifact: dict[str, Any]) -> None:
    if artifact.get("feature_version") != FEATURE_VERSION or artifact.get("features") != list(
        FEATURE_NAMES
    ):
        raise ValueError("Acquisition model feature schema mismatch")
    weights = np.asarray(artifact.get("weights"), dtype=float)
    if weights.shape != (len(FEATURE_NAMES),) or not np.isfinite(weights).all():
        raise ValueError("Invalid acquisition model weights")


def _fit(x: list[list[float]], y: list[float], penalty: float) -> np.ndarray:
    # Regularized linear least squares, solved without an inverse or executable artifacts.
    matrix, targets = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    return np.linalg.solve(
        matrix.T @ matrix + penalty * np.eye(matrix.shape[1]), matrix.T @ targets
    )


def training_rows(
    store: LearningStore, limit: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    judgments: dict[str, list[dict[str, Any]]] = {}
    preferences = []
    for row in store.latest_feedback():
        if row["kind"] == "preference":
            if row["objective"] == "corpus_usefulness" and row["preference"] != "unsure":
                preferences.append(row)
        elif row["judgment"] != "unsure":
            judgments.setdefault(row["decision_id"], []).append(row)
    rows = []
    for key, ratings in judgments.items():
        item = store.get(key)
        if item["status"] != "completed":
            continue  # Outages/partial jobs are not negative taste examples.
        target = sum(row["judgment"] == "useful" for row in ratings) / len(ratings)
        rows.append(
            {
                "id": key,
                "actor": item["chosen"]["actor"],
                "at": item["created_at"],
                "x": item["chosen_features"],
                "y": target,
                "feedback_ids": [row["event_id"] for row in ratings],
            }
        )
    rows.sort(key=lambda row: (row["at"], row["id"]))
    return rows[-limit:], preferences[-limit:]


def train(store: LearningStore, config: LearningConfig) -> dict[str, Any]:
    rows, preferences = training_rows(store, config.max_training_labels)
    artists = {row["actor"] for row in rows}
    if len(rows) < config.minimum_labels or len(artists) < config.minimum_artists:
        return {
            "status": "needs_feedback",
            "labels": len(rows),
            "artists": len(artists),
            "minimum_labels": config.minimum_labels,
            "minimum_artists": config.minimum_artists,
        }

    # Later decisions from entirely held-out artists; no artist style leakage.
    cutoff = rows[max(1, int(len(rows) * 0.8))]["at"]
    held_artists = {row["actor"] for row in rows if row["at"] >= cutoff}
    training = [row for row in rows if row["actor"] not in held_artists and row["at"] < cutoff]
    validation = [row for row in rows if row["actor"] in held_artists and row["at"] >= cutoff]
    if len(training) < 4 or len(validation) < 2 or len({row["y"] for row in training}) < 2:
        return {
            "status": "needs_diverse_feedback",
            "labels": len(rows),
            "artists": len(artists),
            "message": "Need useful and non-useful labels, with earlier and later disjoint artists.",
        }

    x, y = [r["x"] for r in training], [r["y"] for r in training]
    train_ids = {row["id"] for row in training}
    used_preferences = []
    for preference in preferences:
        if preference["left_id"] not in train_ids or preference["right_id"] not in train_ids:
            continue
        left, right = store.get(preference["left_id"]), store.get(preference["right_id"])
        x.append((np.asarray(left["chosen_features"]) - right["chosen_features"]).tolist())
        y.append({"left": 1.0, "right": -1.0, "tie": 0.0}[preference["preference"]])
        used_preferences.append(preference["event_id"])
    weights = _fit(x, y, config.ridge_penalty)
    prediction = np.clip(np.asarray([row["x"] for row in validation]) @ weights, 0, 1)
    truth = np.asarray([row["y"] for row in validation])
    baseline = float(np.mean([row["y"] for row in training]))
    errors = (prediction - truth) ** 2
    baseline_errors = (baseline - truth) ** 2
    # Cluster bootstrap by artist rather than treating correlated images as independent.
    by_artist = [
        [i for i, row in enumerate(validation) if row["actor"] == artist]
        for artist in sorted(held_artists)
    ]
    rng = np.random.default_rng(0)
    differences = []
    for _ in range(300):
        indices = [
            i for group in rng.integers(0, len(by_artist), len(by_artist)) for i in by_artist[group]
        ]
        differences.append(float(np.mean(baseline_errors[indices] - errors[indices])))
    low, high = np.quantile(differences, [0.025, 0.975]).tolist()
    report = {
        "validation_mse": float(errors.mean()),
        "baseline_mse": float(baseline_errors.mean()),
        "improvement_ci95": [low, high],
        "train_labels": len(training),
        "validation_labels": len(validation),
        "train_artists": len(artists - held_artists),
        "validation_artists": len(held_artists),
        "cutoff": cutoff,
        "train_ids": [r["id"] for r in training],
        "validation_ids": [r["id"] for r in validation],
        "canary_eligible": low > 0 and len(validation) >= 6 and len(held_artists) >= 3,
        "semantics": "Human batch-usefulness regression; not calibrated probability or policy uplift.",
    }
    evidence = {
        "feature_version": FEATURE_VERSION,
        "features": list(FEATURE_NAMES),
        "weights": weights.tolist(),
        "report": report,
        "configuration": config.model_dump(),
        "feedback_ids": sorted(
            [key for row in rows for key in row["feedback_ids"]] + used_preferences
        ),
    }
    artifact_id = hashlib.sha256(encode(evidence).encode()).hexdigest()[:24]
    artifact = {**evidence, "id": artifact_id, "created_at": now()}
    if store.artifact(artifact_id) is None:
        store.save_artifact(artifact)
    return {"status": "trained", "artifact": artifact}
