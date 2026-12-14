"""Pydantic v2 schemas for generated documents, human approvals, and application tracking."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ApprovalStatus(str, Enum):
    """Human-in-the-loop approval states (default is PENDING)."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    NEEDS_EDITING = "NEEDS_EDITING"
    INVALIDATED = "INVALIDATED"


class ApplicationStatus(str, Enum):
    """Lifecycle statuses for tracked job applications."""

    SAVED = "SAVED"
    DOCUMENTS_DRAFTED = "DOCUMENTS_DRAFTED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    READY_TO_SUBMIT = "READY_TO_SUBMIT"
    SUBMITTED = "SUBMITTED"
    MANUAL_SUBMISSION_REQUIRED = "MANUAL_SUBMISSION_REQUIRED"
    INTERVIEW = "INTERVIEW"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"
    ERROR = "ERROR"


class SubmissionStatus(str, Enum):
    """Accurate outcome states for individual submission attempts."""

    NOT_STARTED = "NOT_STARTED"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    SUBMITTED = "SUBMITTED"
    FAILED = "FAILED"
    MANUAL_HANDOFF = "MANUAL_HANDOFF"
    UNKNOWN = "UNKNOWN"


class GeneratedDocuments(BaseModel):
    """Metadata and version binding for job-specific generated documents."""

    model_config = ConfigDict(str_strip_whitespace=True)

    document_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    job_id: str = Field(min_length=1)
    candidate_id: str | None = None
    candidate_fingerprint: str | None = None
    job_fingerprint: str | None = None
    cover_letter_path: str | None = None
    tailored_resume_path: str | None = None
    content_version: str = Field(min_length=1)
    fact_check_warnings: list[str] = Field(default_factory=list)
    missing_information_warnings: list[str] = Field(default_factory=list)
    approval_status: ApprovalStatus = ApprovalStatus.PENDING
    is_stale: bool = False
    stale_reason: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("fact_check_warnings", "missing_information_warnings")
    @classmethod
    def _clean_warnings(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]


class ApprovalRecord(BaseModel):
    """Backend-enforced approval decision bound to an exact workflow, job, and document version."""

    model_config = ConfigDict(str_strip_whitespace=True)

    approval_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    workflow_id: str | None = None
    candidate_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    document_id: str | None = None
    content_version: str = Field(min_length=1)
    decision: ApprovalStatus = ApprovalStatus.PENDING
    reviewer_notes: str = ""
    invalidation_reason: str | None = None
    decided_at: datetime | None = None

    @property
    def selected_job_id(self) -> str:
        return self.job_id

    @property
    def approval_timestamp(self) -> datetime | None:
        return self.decided_at


class ApplicationRecord(BaseModel):
    """Persistent application record stored in SQLite."""

    model_config = ConfigDict(str_strip_whitespace=True)

    application_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    candidate_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    status: ApplicationStatus = ApplicationStatus.SAVED
    match_score: float | None = Field(default=None, ge=0.0, le=100.0)
    approval_timestamp: datetime | None = None
    submission_timestamp: datetime | None = None
    submission_method: str = Field(default="manual", min_length=1)
    notes: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def _validate_timestamps(self) -> "ApplicationRecord":
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot be earlier than created_at.")
        if (
            self.approval_timestamp is not None
            and self.submission_timestamp is not None
            and self.submission_timestamp < self.approval_timestamp
        ):
            raise ValueError("submission_timestamp cannot precede approval_timestamp.")
        return self


Application = ApplicationRecord
