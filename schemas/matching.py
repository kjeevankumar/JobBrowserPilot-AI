"""Pydantic v2 schemas for deterministic, explainable job matching."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _clean_items(values: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        text = item.strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            cleaned.append(text)
    return cleaned


class JobMatch(BaseModel):
    """Explainable fit score and skill breakdown between a candidate and a job."""

    model_config = ConfigDict(str_strip_whitespace=True)

    candidate_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    score: float = Field(ge=0.0, le=100.0)
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    matched_required_skills: list[str] = Field(default_factory=list)
    missing_required_skills: list[str] = Field(default_factory=list)
    matched_preferred_skills: list[str] = Field(default_factory=list)
    missing_preferred_skills: list[str] = Field(default_factory=list)
    related_skills: list[str] = Field(default_factory=list)
    experience_fit: str = Field(min_length=1)
    role_fit: str = "Unknown"
    location_fit: str = "Unknown"
    education_fit: str = "Unknown"
    dimension_scores: dict[str, float] = Field(default_factory=dict)
    data_completeness: float = Field(default=1.0, ge=0.0, le=1.0)
    warnings: list[str] = Field(default_factory=list)
    is_sample: bool = False
    explanation: str = Field(min_length=1)
    scoring_version: str = Field(default="1.0.0", min_length=1)

    @field_validator(
        "matched_skills",
        "missing_skills",
        "matched_required_skills",
        "missing_required_skills",
        "matched_preferred_skills",
        "missing_preferred_skills",
        "related_skills",
        "warnings",
    )
    @classmethod
    def _clean_skills(cls, value: list[str]) -> list[str]:
        return _clean_items(value)
