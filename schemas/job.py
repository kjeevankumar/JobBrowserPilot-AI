"""Pydantic v2 schemas for normalized job postings and extracted job requirements."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _clean_unique_list(values: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        text = item.strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            cleaned.append(text)
    return cleaned


class JobSource(str, Enum):
    """Permitted job discovery and fallback sources."""

    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ARBEITNOW = "arbeitnow"
    REMOTIVE = "remotive"
    JOBICY = "jobicy"
    HIMALAYAS = "himalayas"
    PLAYWRIGHT = "playwright"
    MANUAL = "manual"
    SAMPLE = "sample"


class JobRequirements(BaseModel):
    """Structured requirements parsed from a job description."""

    model_config = ConfigDict(str_strip_whitespace=True)

    required_skills: list[str] = Field(default_factory=list)
    preferred_skills: list[str] = Field(default_factory=list)
    experience_requirement: str | None = None
    min_years_experience: float | None = Field(default=None, ge=0.0, le=50.0)
    education_requirement: str | None = None
    responsibilities: list[str] = Field(default_factory=list)

    @field_validator("required_skills", "preferred_skills")
    @classmethod
    def _clean_skills(cls, value: list[str]) -> list[str]:
        return _clean_unique_list(value)

    @field_validator("responsibilities")
    @classmethod
    def _clean_responsibilities(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]


class JobPosting(BaseModel):
    """Normalized job posting record shared across discovery, matching, and tracking."""

    model_config = ConfigDict(str_strip_whitespace=True)

    job_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    company: str | None = None
    location: str | None = None
    description: str = Field(min_length=1)
    required_skills: list[str] = Field(default_factory=list)
    preferred_skills: list[str] = Field(default_factory=list)
    experience_requirement: str | None = None
    requirements: JobRequirements | None = None
    job_url: str | None = None
    source: JobSource
    retrieved_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    is_sample: bool = False

    @field_validator("required_skills", "preferred_skills")
    @classmethod
    def _clean_skill_lists(cls, value: list[str]) -> list[str]:
        return _clean_unique_list(value)

    @field_validator("job_url")
    @classmethod
    def _validate_job_url(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        lowered = value.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            raise ValueError("job_url must start with http:// or https://")
        return value

    @model_validator(mode="after")
    def _enforce_sample_flag_and_sync_requirements(self) -> "JobPosting":
        if self.source == JobSource.SAMPLE:
            self.is_sample = True
        if self.requirements is not None:
            if not self.required_skills and self.requirements.required_skills:
                self.required_skills = list(self.requirements.required_skills)
            if not self.preferred_skills and self.requirements.preferred_skills:
                self.preferred_skills = list(self.requirements.preferred_skills)
            if self.experience_requirement is None and self.requirements.experience_requirement:
                self.experience_requirement = self.requirements.experience_requirement
        return self


Job = JobPosting
