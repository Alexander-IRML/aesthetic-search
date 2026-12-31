from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class LearningConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    mode: Literal["off", "shadow", "canary"] = "shadow"
    version: str = "acquisition-v1"
    epsilon: float = Field(default=0.15, gt=0, le=1)
    max_choices: int = Field(default=64, ge=2, le=256)
    max_canary_decisions: int = Field(default=20, ge=1, le=100)
    minimum_labels: int = Field(default=30, ge=6)
    minimum_artists: int = Field(default=10, ge=4)
    max_training_labels: int = Field(default=5000, ge=30, le=20000)
    ridge_penalty: float = Field(default=2.0, gt=0)
    coverage_weight: float = Field(default=0.15, ge=0, le=0.5)

    @model_validator(mode="after")
    def validate_limits(self) -> "LearningConfig":
        if self.minimum_labels > self.max_training_labels:
            raise ValueError("minimum_labels exceeds training window")
        return self
