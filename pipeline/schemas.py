"""Pydantic models: the shape every LLM answer must have (PRD 6.4, 9.2, v1.1 17.2).

Pydantic rejects wrong enums / out-of-range severity, which triggers a retry.
The same models are sent to Gemini as the response schema.
"""
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field

import config

# Built from config so each fixed list lives in exactly one place.
JourneyStage = Enum("JourneyStage", {stage: stage for stage in config.JOURNEY_STAGES}, type=str)
IssueType = Enum("IssueType", {t: t for t in config.ISSUE_TYPES}, type=str)

# Fields the model must fill when a review IS actionable (checked in guards.check_batch).
ACTIONABLE_FIELDS = ("journey_stage", "issue_type", "issue_label", "severity")


class ReviewTag(BaseModel):
    """One review's tags.

    v1.1 slim output: for non-actionable reviews the model returns only id,
    is_actionable and sentiment, so every other field is optional. Code fills
    the defaults; this cuts output tokens on praise and vague rants.
    """

    id: str
    is_actionable: bool
    sentiment: Literal["negative", "mixed", "positive"]
    journey_stage: Optional[JourneyStage] = None
    issue_type: Optional[IssueType] = None
    issue_label: Optional[str] = None
    severity: Optional[int] = Field(default=None, ge=1, le=3)
    # v4: a 3-way choice instead of true/false. Giving "warns others" its own option
    # stops small models counting "don't buy" as churn. Code maps leaving -> churn_signal.
    churn: Optional[Literal["leaving", "warns_others", "none"]] = None
    evidence_quote: Optional[str] = None


class TagBatch(BaseModel):
    tags: list[ReviewTag]


class Theme(BaseModel):
    """Step 2 output: one product theme grouping several issue labels (PRD 6.5)."""

    theme_name: str
    description: str
    primary_journey_stage: JourneyStage
    labels: list[str]


class ThemeSet(BaseModel):
    themes: list[Theme]
