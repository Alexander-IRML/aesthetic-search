from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import uuid

import numpy as np
import pytest

from artsearch.discovery.learning.cli import main
from artsearch.discovery.learning.config import LearningConfig
from artsearch.discovery.learning.model import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    features,
    predict,
    training_rows,
)
from artsearch.discovery.learning.schemas import BatchPreference, CorpusFeedback
from artsearch.discovery.learning.service import AcquisitionLearner, importance_estimate


def options(count: int = 3) -> tuple[list[dict], dict]:
    actions = [
        {"actor": f"did:plc:{i}", "kind": "expand", "depth": i, "revisit": False}
        for i in range(count)
    ]
    inventory = {
        "nodes": [
            {
                "actor": action["actor"],
                "eligible": True,
                "corpus_count": i * 10,
                "creator_score": i / max(count, 1),
                "score_components": {"art_relevance": 0.8},
            }
            for i, action in enumerate(actions)
        ]
    }
    return actions, inventory


def record(
    service: AcquisitionLearner,
    *,
    actor: str = "did:plc:a",
    score: float = 0.5,
    status: str = "completed",
    created_at: str | None = None,
) -> str:
    action = {"actor": actor, "kind": "expand", "depth": 1, "revisit": False}
    _, key = service.choose([action], {"nodes": [{"actor": actor, "creator_score": score}]}, {})
    if created_at:
        # Test-only deterministic clock; production evidence is never rewritten.
        import json

        item = service.store.get(key)
        item.pop("status")
        item.pop("outcome")
        item["created_at"] = created_at
        with service.store.connect() as db:
            db.execute(
                "UPDATE decisions SET created_at=?,evidence=? WHERE id=?",
                (created_at, json.dumps(item), key),
            )
    service.finish(key, {"counters": {"api_requests": 10, "imported": 3}, "samples": []}, status)
    return key


def label(
    service: AcquisitionLearner, key: str, judgment: str = "useful", reviewer: str = "tester"
) -> CorpusFeedback:
    item = CorpusFeedback(event_id=uuid.uuid4(), decision_id=key, judgment=judgment)
    service.store.submit(item, reviewer)
    return item


def seed_artifact(service: AcquisitionLearner) -> str:
    weights = np.zeros(len(FEATURE_NAMES))
    weights[FEATURE_NAMES.index("creator_score")] = 1
    artifact = {
        "id": "fixture-model",
        "created_at": "2026-01-01T00:00:00Z",
        "feature_version": FEATURE_VERSION,
        "features": list(FEATURE_NAMES),
        "weights": weights.tolist(),
        "report": {"canary_eligible": True},
    }
    service.store.save_artifact(artifact)
    return artifact["id"]


def test_shadow_keeps_baseline_and_separates_executed_from_proposed_probabilities(
    tmp_path: Path,
) -> None:
    learner = AcquisitionLearner(tmp_path, LearningConfig(coverage_weight=0))
    seed_artifact(learner)
    actions, inventory = options()
    index, key = learner.choose(actions, inventory, {"remaining_requests": 100})
    assert index == 0
    decision = learner.store.get(key)
    assert decision["shadow_choice"] == actions[2]
    assert [choice["probability"] for choice in decision["choices"]] == [1, 0, 0]
    assert sum(choice["shadow_probability"] for choice in decision["choices"]) == pytest.approx(1)
    assert decision["context"]["remaining_requests"] == 100
    assert decision["feature_version"] == FEATURE_VERSION
    assert decision["status"] == "pending"


def test_canary_needs_promotion_and_is_capped_and_refresh_stays_deterministic(
    tmp_path: Path,
) -> None:
    learner = AcquisitionLearner(
        tmp_path, LearningConfig(mode="canary", max_canary_decisions=2), rng=random.Random(7)
    )
    key = seed_artifact(learner)
    actions, inventory = options()
    _, first = learner.choose(actions, inventory, {})
    assert learner.store.get(first)["mode"] == "shadow"
    learner.promote(key)
    for _ in range(2):
        index, decision_id = learner.choose(actions, inventory, {})
        item = learner.store.get(decision_id)
        assert item["mode"] == "canary"
        assert item["selection_probability"] == item["choices"][index]["probability"]
        assert all(choice["probability"] > 0 for choice in item["choices"])
    _, capped = learner.choose(actions, inventory, {})
    assert learner.store.get(capped)["mode"] == "shadow"
    learner.canary_used = 0
    for action in actions:
        action["kind"] = "refresh"
    assert learner.choose(actions, inventory, {})[0] == 0
    assert learner.canary_used == 0
    learner.store.promote(None, "rollback")
    assert learner.store.artifact(promoted=True) is None


def test_unknown_signals_are_masked_and_no_post_action_data_leaks() -> None:
    vector = features({"kind": "expand"}, {"outcome": {"accepted": 100}})
    assert vector[FEATURE_NAMES.index("creator_score_known")] == 0
    assert vector[FEATURE_NAMES.index("corpus_count_known")] == 0
    assert np.isfinite(vector).all()
    assert len(vector) == len(FEATURE_NAMES)
    with pytest.raises(ValueError, match="schema"):
        predict({"feature_version": "old"}, vector)


def test_feedback_replay_history_unsure_and_taste_separation(tmp_path: Path) -> None:
    learner = AcquisitionLearner(tmp_path, LearningConfig())
    first, second = record(learner), record(learner, actor="did:plc:b")
    item = label(learner, first)
    assert not learner.store.submit(item, "tester")
    with pytest.raises(ValueError, match="already used"):
        learner.store.submit(item.model_copy(update={"judgment": "not_useful"}), "tester")
    label(learner, first, "unsure")
    label(learner, second, "not_useful")
    personal = BatchPreference(
        event_id=uuid.uuid4(),
        left_id=first,
        right_id=second,
        preference="left",
        objective="personal_taste",
    )
    learner.store.submit(personal, "tester")
    rows, pairs = training_rows(learner.store, 100)
    assert len(rows) == 1 and rows[0]["id"] == second
    assert pairs == []
    assert learner.store.counts()["feedback"] == 4
    assert learner.store.get(first)["chosen"]["actor"] == "did:plc:a"
    with pytest.raises(ValueError):
        BatchPreference(event_id=uuid.uuid4(), left_id=first, right_id=first, preference="tie")


def test_incomplete_and_partial_jobs_are_not_negative_training_examples(tmp_path: Path) -> None:
    learner = AcquisitionLearner(tmp_path, LearningConfig())
    paused = record(learner, status="paused")
    with pytest.raises(ValueError, match="Only completed"):
        label(learner, paused)
    partial = record(learner, status="partial")
    label(learner, partial, "not_useful")
    assert training_rows(learner.store, 10)[0] == []
    _, pending = learner.choose(*options(), {})
    learner.begin_session()
    assert learner.store.get(pending)["status"] == "interrupted"


def test_completion_replay_is_idempotent_but_conflicting_evidence_fails(tmp_path: Path) -> None:
    learner = AcquisitionLearner(tmp_path, LearningConfig())
    key = record(learner)
    original = learner.store.get(key)["outcome"]
    learner.finish(key, original, "completed")
    assert learner.store.counts()["outcomes"] == 1
    with pytest.raises(ValueError, match="immutable"):
        learner.finish(key, {}, "error")
    assert learner.store.get(key)["outcome"] == original


def test_train_uses_disjoint_artists_and_later_data_and_serializes_safe_model(
    tmp_path: Path,
) -> None:
    learner = AcquisitionLearner(tmp_path, LearningConfig())
    origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert learner.train()["status"] == "needs_feedback"
    keys = []
    for i in range(60):
        score = float(i % 2)
        key = record(
            learner,
            actor=f"did:plc:train-{i}",
            score=score,
            created_at=(origin + timedelta(hours=i)).isoformat(),
        )
        label(learner, key, "useful" if score else "not_useful")
        keys.append(key)
    learner.store.submit(
        BatchPreference(
            event_id=uuid.uuid4(), left_id=keys[1], right_id=keys[0], preference="left"
        ),
        "tester",
    )
    result = learner.train()
    assert result["status"] == "trained"
    artifact = result["artifact"]
    report = artifact["report"]
    training = [learner.store.get(key) for key in report["train_ids"]]
    validation = [learner.store.get(key) for key in report["validation_ids"]]
    assert not {row["chosen"]["actor"] for row in training} & {
        row["chosen"]["actor"] for row in validation
    }
    assert max(row["created_at"] for row in training) < min(row["created_at"] for row in validation)
    assert report["validation_mse"] < report["baseline_mse"]
    assert report["canary_eligible"]
    assert learner.store.artifact(promoted=True) is None
    assert learner.train()["artifact"]["id"] == artifact["id"]
    assert learner.store.counts()["artifacts"] == 1
    learner.promote(artifact["id"])
    assert learner.store.artifact(promoted=True)["id"] == artifact["id"]
    assert learner.summary()["policy_uplift"] is None


def test_bad_artifacts_and_offline_estimate_require_support(tmp_path: Path) -> None:
    learner = AcquisitionLearner(tmp_path, LearningConfig())
    artifact_id = seed_artifact(learner)
    with learner.store.connect() as db:
        db.execute(
            "UPDATE artifacts SET evidence=json_set(evidence,'$.report.canary_eligible',json('false'))"
        )
    with pytest.raises(ValueError, match="held-out"):
        learner.promote(artifact_id)
    assert importance_estimate([{"full_support": False, "reward": 1}])["estimate"] is None
    result = importance_estimate(
        [
            {
                "full_support": True,
                "reward": 1,
                "behavior_probability": 0.5,
                "target_probability": 0.5,
            }
        ]
    )
    assert result["estimate"] == 1
    with pytest.raises(ValueError):
        importance_estimate(
            [
                {
                    "full_support": True,
                    "reward": 1,
                    "behavior_probability": 0,
                    "target_probability": 0.5,
                }
            ]
        )


def test_cli_does_not_collect_or_promote_on_training(tmp_path: Path, capsys) -> None:
    assert main(["--root", str(tmp_path), "train"]) == 0
    assert "needs_feedback" in capsys.readouterr().out
    assert main(["--root", str(tmp_path), "rollback"]) == 0
    assert '"promoted": null' in capsys.readouterr().out


def test_choice_window_is_bounded_and_logs_truncation(tmp_path: Path) -> None:
    learner = AcquisitionLearner(tmp_path, LearningConfig(max_choices=2))
    _, key = learner.choose(*options(6), {})
    decision = learner.store.get(key)
    assert decision["eligible_count"] == 6
    assert len(decision["choices"]) == 2
    assert decision["candidate_set_truncated"]
