from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CorpusFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    decision_id: UUID
    judgment: Literal["useful", "redundant", "not_useful", "unsure"]
    note: str = Field(default="", max_length=2000)
    review_seconds: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)


class BatchPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    left_id: UUID
    right_id: UUID
    preference: Literal["left", "right", "tie", "unsure"]
    objective: Literal["corpus_usefulness", "personal_taste"] = "corpus_usefulness"
    note: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def distinct(self) -> "BatchPreference":
        if self.left_id == self.right_id:
            raise ValueError("Compare two different discovery batches")
        return self
