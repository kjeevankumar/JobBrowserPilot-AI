"""Pydantic v2 data contracts for JobPilot AI."""

from schemas.application import (
    Application,
    ApplicationRecord,
    ApplicationStatus,
    ApprovalRecord,
    ApprovalStatus,
    GeneratedDocuments,
    SubmissionStatus,
)
from schemas.candidate import (
    CandidateProfile,
    EducationItem,
    ExperienceItem,
    ProjectItem,
)
from schemas.job import Job, JobPosting, JobRequirements, JobSource
from schemas.matching import JobMatch
from schemas.workflow import WorkflowRunStatus, WorkflowStage, WorkflowState

__all__ = [
    "Application",
    "ApplicationRecord",
    "ApplicationStatus",
    "ApprovalRecord",
    "ApprovalStatus",
    "CandidateProfile",
    "EducationItem",
    "ExperienceItem",
    "GeneratedDocuments",
    "Job",
    "JobMatch",
    "JobPosting",
    "JobRequirements",
    "JobSource",
    "ProjectItem",
    "SubmissionStatus",
    "WorkflowRunStatus",
    "WorkflowStage",
    "WorkflowState",
]
