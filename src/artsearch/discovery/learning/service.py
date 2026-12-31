from __future__ import annotations

import math
from pathlib import Path
import random
from typing import Any
import uuid

import numpy as np

from artsearch.discovery.learning.config import LearningConfig
from artsearch.discovery.learning.model import (
    FEATURE_VERSION,
    features,
    predict,
    train,
    validate_artifact,
)
from artsearch.discovery.learning.store import LearningStore, now


class AcquisitionLearner:
    """Ranks only the supplied eligible queue. Refresh obligations stay deterministic."""

    def __init__(
        self, root: Path, config: LearningConfig, *, rng: random.Random | None = None
    ) -> None:
        self.store = LearningStore(root)
        self.config = config
        self.rng = rng or random.SystemRandom()
        self.session_id = str(uuid.uuid4())
        self.canary_used = 0

    def begin_session(self) -> None:
        self.store.recover()
        self.session_id = str(uuid.uuid4())
        self.canary_used = 0

    def choose(
        self, actions: list[dict[str, Any]], inventory: dict[str, Any], context: dict[str, Any]
    ) -> tuple[int, str | None]:
        if not actions or self.config.mode == "off":
            return 0, None
        choices = actions[: self.config.max_choices]
        nodes = {node["actor"]: node for node in inventory["nodes"]}
        vectors = [features(action, nodes.get(action["actor"], {})) for action in choices]
        artifact = self.store.artifact(promoted=self.config.mode == "canary")
        if artifact is not None:
            validate_artifact(artifact)
        estimates = [predict(artifact, vector) for vector in vectors]
        # Coverage is a transparent representation proxy, never a claim of style novelty.
        coverage = [
            1 / (1 + max(0, nodes.get(action["actor"], {}).get("corpus_count") or 0))
            if nodes.get(action["actor"], {}).get("corpus_count") is not None
            else 0.0
            for action in choices
        ]
        scores = [
            (value if value is not None else 0.5) * (1 - self.config.coverage_weight)
            + gain * self.config.coverage_weight
            for value, gain in zip(estimates, coverage)
        ]
        best = int(np.argmax(scores))
        proposed = [self.config.epsilon / len(choices)] * len(choices)
        proposed[best] += 1 - self.config.epsilon
        canary = (
            self.config.mode == "canary"
            and artifact is not None
            and artifact["report"]["canary_eligible"]
            and self.canary_used < self.config.max_canary_decisions
            and choices[0]["kind"] == "expand"
        )
        probabilities = proposed if canary else [1.0] + [0.0] * (len(choices) - 1)
        index = (
            self.rng.choices(range(len(choices)), weights=probabilities, k=1)[0] if canary else 0
        )
        self.canary_used += int(canary)
        decision_id = str(uuid.uuid4())
        self.store.decision(
            {
                "id": decision_id,
                "created_at": now(),
                "session_id": self.session_id,
                "feature_version": FEATURE_VERSION,
                "policy_version": self.config.version,
                "model_id": artifact["id"] if artifact else None,
                "mode": "canary" if canary else "shadow",
                "requested_mode": self.config.mode,
                "configuration": self.config.model_dump(),
                "context": context,
                "eligible_count": len(actions),
                "candidate_set_truncated": len(actions) > len(choices),
                "choices": [
                    {
                        "action": action,
                        "features": vector,
                        "probability": probability,
                        "shadow_probability": shadow,
                        "predicted_usefulness": estimate,
                        "coverage_proxy": gain,
                        "score": score,
                    }
                    for action, vector, probability, shadow, estimate, gain, score in zip(
                        choices, vectors, probabilities, proposed, estimates, coverage, scores
                    )
                ],
                "chosen": choices[index],
                "chosen_index": index,
                "chosen_features": vectors[index],
                "selection_probability": probabilities[index],
                "shadow_choice": choices[best],
                "canary_used": self.canary_used,
            }
        )
        return index, decision_id

    def finish(self, decision_id: str | None, summary: dict[str, Any], status: str) -> None:
        if decision_id:
            self.store.finish(decision_id, status, summary)

    def train(self) -> dict[str, Any]:
        return train(self.store, self.config)

    def promote(self, artifact_id: str) -> None:
        artifact = self.store.artifact(artifact_id)
        if artifact is None:
            raise KeyError("Unknown acquisition model")
        validate_artifact(artifact)
        if not artifact["report"]["canary_eligible"]:
            raise ValueError("Model has not passed held-out canary readiness checks")
        self.store.promote(
            artifact_id, "Operator approved bounded canary; configuration must also enable it."
        )

    def summary(self) -> dict[str, Any]:
        recent = self.store.recent(40)
        artifact = self.store.artifact()
        promoted = self.store.artifact(promoted=True)
        latest = self.store.latest_feedback()
        judged = {row["decision_id"]: row for row in latest if row["kind"] == "judgment"}
        completed = [item for item in recent if item["status"] == "completed"]
        observed = [
            item
            for item in completed
            if item["id"] in judged and judged[item["id"]]["judgment"] != "unsure"
        ]
        shares: dict[str, int] = {}
        for item in completed:
            actor = item["chosen"]["actor"]
            shares[actor] = shares.get(actor, 0) + 1
        totals = {
            key: sum(item["outcome"].get("counters", {}).get(key, 0) for item in completed)
            for key in ("api_requests", "imported", "duplicates", "errors")
        }
        return {
            "mode": self.config.mode,
            "counts": self.store.counts(),
            "minimum_labels": self.config.minimum_labels,
            "minimum_artists": self.config.minimum_artists,
            "promoted_model": promoted["id"] if promoted else None,
            "model": {key: artifact[key] for key in ("id", "created_at", "report")}
            if artifact
            else None,
            "recent": [
                {
                    key: value
                    for key, value in item.items()
                    if key not in {"choices", "chosen_features"}
                }
                | {"judgment": judged.get(item["id"])}
                for item in recent
            ],
            "recent_completed": len(completed),
            "pending_review": [
                {
                    key: value
                    for key, value in item.items()
                    if key not in {"choices", "chosen_features"}
                }
                for item in self.store.pending_review()
            ],
            "labeled_recent_batches": len(observed),
            "recent_useful_batch_rate": sum(
                judged[item["id"]]["judgment"] == "useful" for item in observed
            )
            / len(observed)
            if observed
            else None,
            "review_minutes": sum(
                row.get("review_seconds") or 0 for row in latest if row["kind"] == "judgment"
            )
            / 60,
            "recent_distinct_artists": len(shares),
            "recent_top_artist_share": max(shares.values()) / len(completed) if completed else None,
            "recent_totals": totals,
            "imports_per_100_requests": 100 * totals["imported"] / totals["api_requests"]
            if totals["api_requests"]
            else None,
            "policy_uplift": None,
            "evaluation_note": "Shadow decisions have no counterfactual support for unchosen artists. No policy uplift is claimed.",
            "sac_status": "deferred_until_sequential_value_is_demonstrated",
        }


def importance_estimate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Optional IPS diagnostic for complete, supported randomized feedback only."""
    if not rows or any(not row.get("full_support") or row.get("reward") is None for row in rows):
        return {"status": "unsupported", "estimate": None}
    weights, values = [], []
    for row in rows:
        behavior, target, reward = (
            float(row[key]) for key in ("behavior_probability", "target_probability", "reward")
        )
        if (
            not all(math.isfinite(v) for v in (behavior, target, reward))
            or not 0 < behavior <= 1
            or not 0 <= target <= 1
            or not 0 <= reward <= 1
        ):
            raise ValueError("Invalid off-policy observation")
        weights.append(target / behavior)
        values.append(weights[-1] * reward)
    return {
        "status": "diagnostic_only",
        "estimate": float(np.mean(values)),
        "effective_sample_size": sum(weights) ** 2 / sum(w * w for w in weights)
        if any(weights)
        else 0.0,
        "observations": len(rows),
    }
