"""Pydantic v2 schemas for candidate profiles extracted from resumes."""

from __future__ import annotations

from datetime import datetime
import re
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _clean_str_list(values: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        text = item.strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            cleaned.append(text)
    return cleaned


class EducationItem(BaseModel):
    """Structured education entry from a candidate resume."""

    model_config = ConfigDict(str_strip_whitespace=True)

    institution: str = Field(min_length=1)
    degree: str | None = None
    field_of_study: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    grade: str | None = None


class ExperienceItem(BaseModel):
    """Structured work or internship experience entry."""

    model_config = ConfigDict(str_strip_whitespace=True)

    company: str = Field(min_length=1)
    title: str = Field(min_length=1)
    location: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    is_current: bool = False
    responsibilities: list[str] = Field(default_factory=list)

    @field_validator("responsibilities")
    @classmethod
    def _clean_responsibilities(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]


class ProjectItem(BaseModel):
    """Structured project entry from a candidate resume."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1)
    description: str | None = None
    technologies: list[str] = Field(default_factory=list)
    url: str | None = None

    @field_validator("technologies")
    @classmethod
    def _clean_technologies(cls, value: list[str]) -> list[str]:
        return _clean_str_list(value)


class CandidateProfile(BaseModel):
    """Validated, fact-grounded candidate profile."""

    model_config = ConfigDict(str_strip_whitespace=True)

    candidate_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    target_role: str | None = None
    preferred_location: str | None = None
    experience_years: float | None = Field(default=None, ge=0.0, le=70.0)
    skills: list[str] = Field(default_factory=list)
    technical_skills: list[str] = Field(default_factory=list)
    soft_skills: list[str] = Field(default_factory=list)
    education: list[EducationItem] = Field(default_factory=list)
    experience: list[ExperienceItem] = Field(default_factory=list)
    projects: list[ProjectItem] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    achievements: list[str] = Field(default_factory=list)
    source_resume_filename: str = Field(min_length=1)
    extraction_warnings: list[str] = Field(default_factory=list)
    is_verified: bool = False
    verified_at: datetime | None = None

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if not _EMAIL_RE.match(value):
            raise ValueError("Invalid email address format.")
        return value

    @field_validator(
        "skills",
        "technical_skills",
        "soft_skills",
        "certifications",
        "achievements",
        "extraction_warnings",
    )
    @classmethod
    def _deduplicate_lists(cls, value: list[str]) -> list[str]:
        return _clean_str_list(value)

    @model_validator(mode="after")
    def _sync_unified_skills(self) -> "CandidateProfile":
        if self.technical_skills or self.soft_skills:
            self.skills = _clean_str_list(
                [*self.skills, *self.technical_skills, *self.soft_skills]
            )
        return self
