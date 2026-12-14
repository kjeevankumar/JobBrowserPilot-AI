"""Pydantic v2 schemas for deterministic orchestrator workflow state."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class WorkflowStage(str, Enum):
    """Explicit workflow stages aligned with PRD Section 5.12 and Phase 6 orchestration."""

    COLLECT_INPUT = "COLLECT_INPUT"
    ANALYZE_RESUME = "ANALYZE_RESUME"
    REVIEW_CANDIDATE = "REVIEW_CANDIDATE"
    RESEARCH_JOBS = "RESEARCH_JOBS"
    MATCH_JOBS = "MATCH_JOBS"
    AWAIT_JOB_SELECTION = "AWAIT_JOB_SELECTION"
    GENERATE_DOCUMENTS = "GENERATE_DOCUMENTS"
    PENDING_HUMAN_APPROVAL = "PENDING_HUMAN_APPROVAL"
    APPROVED = "APPROVED"
    READY_TO_SUBMIT = "READY_TO_SUBMIT"
    SUBMISSION_OR_MANUAL_HANDOFF = "SUBMISSION_OR_MANUAL_HANDOFF"
    TRACK_APPLICATION = "TRACK_APPLICATION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

    # Explicit Phase 6 aliases pointing to the existing PRD enum values
    DISCOVER_JOBS = "RESEARCH_JOBS"
    PENDING_APPROVAL = "PENDING_HUMAN_APPROVAL"
    SUBMIT_APPLICATION = "SUBMISSION_OR_MANUAL_HANDOFF"


class WorkflowRunStatus(str, Enum):
    """High-level execution status of a workflow run."""

    NOT_STARTED = "NOT_STARTED"
    IN_PROGRESS = "IN_PROGRESS"
    PAUSED_FOR_INPUT = "PAUSED_FOR_INPUT"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class WorkflowState(BaseModel):
    """Typed orchestrator state persisted between workflow transitions."""

    model_config = ConfigDict(str_strip_whitespace=True)

    workflow_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    current_stage: WorkflowStage = WorkflowStage.COLLECT_INPUT
    workflow_status: WorkflowRunStatus = WorkflowRunStatus.NOT_STARTED
    candidate_id: str | None = None
    target_role: str | None = None
    preferred_location: str | None = None
    completed_stages: list[WorkflowStage] = Field(default_factory=list)
    failed_stage: WorkflowStage | None = None
    error_category: str | None = None
    error_message: str | None = None
    discovered_job_ids: list[str] = Field(default_factory=list)
    matching_results_path: str | None = None
    matched_count: int = Field(default=0, ge=0)
    selected_job_id: str | None = None
    selected_document_id: str | None = None
    selected_document_version: str | None = None
    approval_id: str | None = None
    approval_granted: bool = False
    application_id: str | None = None
    retry_count: int = Field(default=0, ge=0)
    progress_percent: int = Field(default=0, ge=0, le=100)
    progress_message: str = "Workflow initialized"
    source_warnings: list[str] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
