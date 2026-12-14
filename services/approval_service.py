"""Backend-enforced Human-in-the-Loop approval recording, invalidation, and validation."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from config.settings import (
    Settings,
    atomic_write_text,
    ensure_contained_path,
    load_settings,
)
from schemas.application import ApprovalRecord, ApprovalStatus, GeneratedDocuments
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
from schemas.workflow import WorkflowState
from services.document_service import check_document_validity, sanitize_filename_part

logger = logging.getLogger("browserpilot.approval_service")


class ApprovalError(Exception):
    """Base error for approval workflow failures."""


class ApprovalValidationError(ApprovalError):
    """Raised when backend approval validation fails."""


class ApprovalValidationResult(BaseModel):
    """Detailed backend validation outcome before entering READY_TO_SUBMIT."""

    is_valid: bool
    reasons: list[str] = Field(default_factory=list)
    approval_record: ApprovalRecord | None = None


def get_approvals_storage_dir(settings: Settings | None = None) -> Path:
    active = settings or load_settings()
    approvals_dir = active.project_root / "data" / "approvals"
    approvals_dir.mkdir(parents=True, exist_ok=True)
    return approvals_dir


def _pair_filename(workflow_id: str | None, job_id: str) -> str:
    wf_part = sanitize_filename_part(workflow_id or "default", max_len=30)
    job_part = sanitize_filename_part(job_id, max_len=40)
    return f"wf_{wf_part}_job_{job_part}.json"


def save_approval_record(
    record: ApprovalRecord,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> Path:
    """Persist an ApprovalRecord to local JSON without logging PII or document contents."""
    target_dir = storage_dir or get_approvals_storage_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)

    safe_id = sanitize_filename_part(record.approval_id, max_len=40)
    payload = record.model_dump_json(indent=2)
    by_id = ensure_contained_path(target_dir, target_dir / f"{safe_id}.json")
    atomic_write_text(by_id, payload)

    pair_path = ensure_contained_path(
        target_dir, target_dir / _pair_filename(record.workflow_id, record.job_id)
    )
    atomic_write_text(pair_path, payload)

    latest_path = ensure_contained_path(target_dir, target_dir / "latest_approval.json")
    atomic_write_text(latest_path, payload)

    logger.info(
        "Saved approval record id='%s' workflow='%s' job='%s' decision='%s' version='%s'.",
        safe_id,
        record.workflow_id,
        record.job_id,
        record.decision.value,
        record.content_version,
    )
    return pair_path


def load_approval_record(
    *,
    workflow_id: str | None = None,
    job_id: str | None = None,
    approval_id: str | None = None,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> ApprovalRecord | None:
    """Load an ApprovalRecord by approval_id, (workflow_id, job_id), or latest."""
    target_dir = storage_dir or get_approvals_storage_dir(settings)
    if approval_id:
        safe_id = sanitize_filename_part(approval_id, max_len=40)
        path = target_dir / f"{safe_id}.json"
    elif job_id:
        path = target_dir / _pair_filename(workflow_id, job_id)
    else:
        path = target_dir / "latest_approval.json"
    try:
        ensure_contained_path(target_dir, path)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        return ApprovalRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ValidationError):
        logger.warning("Failed to parse approval JSON '%s'; returning None.", path.name)
        return None


def list_approval_records(
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> list[ApprovalRecord]:
    """List persisted individual ApprovalRecord files."""
    target_dir = storage_dir or get_approvals_storage_dir(settings)
    if not target_dir.is_dir():
        return []
    records: list[ApprovalRecord] = []
    for path in target_dir.glob("*.json"):
        if path.name == "latest_approval.json" or path.name.startswith("wf_"):
            continue
        try:
            records.append(ApprovalRecord.model_validate_json(path.read_text(encoding="utf-8")))
        except Exception:
            logger.warning("Skipping invalid approval file '%s'.", path.name)
    return records


def record_approval_decision(
    *,
    workflow_id: str,
    candidate: CandidateProfile,
    job: JobPosting,
    documents: GeneratedDocuments,
    decision: ApprovalStatus,
    reviewer_notes: str = "",
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> ApprovalRecord:
    """Record an explicit human decision bound to exact workflow, candidate, job, and document version."""
    if not workflow_id or not workflow_id.strip():
        raise ApprovalValidationError("workflow_id is required to record an approval decision.")
    if decision not in {
        ApprovalStatus.APPROVED,
        ApprovalStatus.REJECTED,
        ApprovalStatus.NEEDS_EDITING,
    }:
        raise ApprovalValidationError(
            f"Explicit review decision must be APPROVED, REJECTED, or NEEDS_EDITING (got {decision.value})."
        )

    if decision == ApprovalStatus.APPROVED:
        if not candidate.is_verified:
            raise ApprovalValidationError(
                "Cannot approve documents for an unverified candidate profile."
            )
        if documents.is_stale:
            raise ApprovalValidationError(
                f"Cannot approve stale documents: {documents.stale_reason or 'regenerate required'}."
            )
        is_valid, reason = check_document_validity(documents, candidate, job)
        if not is_valid:
            raise ApprovalValidationError(f"Cannot approve outdated documents: {reason}")
        if not documents.tailored_resume_path and not documents.cover_letter_path:
            raise ApprovalValidationError(
                "Cannot approve without generated resume or cover letter files."
            )

    now = datetime.now(timezone.utc)
    record = ApprovalRecord(
        workflow_id=workflow_id.strip(),
        candidate_id=candidate.candidate_id,
        job_id=job.job_id,
        document_id=documents.document_id,
        content_version=documents.content_version,
        decision=decision,
        reviewer_notes=reviewer_notes.strip(),
        invalidation_reason=None,
        decided_at=now,
    )
    save_approval_record(record, storage_dir=storage_dir, settings=settings)
    return record


def invalidate_approval_record(
    record: ApprovalRecord,
    reason: str,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> ApprovalRecord:
    """Mark an ApprovalRecord as INVALIDATED and persist the update."""
    updated = record.model_copy(
        update={
            "decision": ApprovalStatus.INVALIDATED,
            "invalidation_reason": reason.strip() or "Document or context changed after review.",
        }
    )
    save_approval_record(updated, storage_dir=storage_dir, settings=settings)
    return updated


def invalidate_approvals_for_job(
    job_id: str,
    reason: str,
    *,
    content_version: str | None = None,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> list[ApprovalRecord]:
    """Invalidate any persisted approvals for a job (optionally scoped to an older version)."""
    target_dir = storage_dir or get_approvals_storage_dir(settings)
    invalidated: list[ApprovalRecord] = []
    for rec in list_approval_records(storage_dir=target_dir, settings=settings):
        if rec.job_id != job_id:
            continue
        if content_version and rec.content_version != content_version:
            continue
        if rec.decision in {ApprovalStatus.APPROVED, ApprovalStatus.PENDING}:
            invalidated.append(
                invalidate_approval_record(rec, reason, storage_dir=target_dir, settings=settings)
            )
    return invalidated


def validate_approval_for_submission(
    *,
    workflow_state: WorkflowState | None,
    candidate: CandidateProfile | None,
    job: JobPosting | None,
    documents: GeneratedDocuments | None,
    approval_record: ApprovalRecord | None,
) -> ApprovalValidationResult:
    """Backend gate enforcing every binding and freshness check before READY_TO_SUBMIT."""
    reasons: list[str] = []

    if workflow_state is None:
        reasons.append("WorkflowState is missing.")
    if candidate is None:
        reasons.append("CandidateProfile is missing.")
    elif not candidate.is_verified:
        reasons.append("CandidateProfile is not verified.")
    if job is None:
        reasons.append("Selected JobPosting is missing.")
    if documents is None:
        reasons.append("GeneratedDocuments metadata is missing.")
    if approval_record is None:
        reasons.append("ApprovalRecord is missing — explicit human approval has not been recorded.")

    if reasons:
        return ApprovalValidationResult(
            is_valid=False,
            reasons=reasons,
            approval_record=approval_record,
        )

    assert workflow_state is not None
    assert candidate is not None
    assert job is not None
    assert documents is not None
    assert approval_record is not None

    if approval_record.decision != ApprovalStatus.APPROVED:
        extra = (
            f" ({approval_record.invalidation_reason})"
            if approval_record.decision == ApprovalStatus.INVALIDATED
            and approval_record.invalidation_reason
            else ""
        )
        reasons.append(
            f"Approval status must be APPROVED, got {approval_record.decision.value}{extra}."
        )

    if approval_record.decided_at is None:
        reasons.append("Approval timestamp (decided_at) is missing.")

    if not approval_record.workflow_id or approval_record.workflow_id != workflow_state.workflow_id:
        reasons.append("Approval workflow_id does not match the active workflow.")

    if approval_record.candidate_id != candidate.candidate_id:
        reasons.append("Approval candidate_id does not match CandidateProfile.")
    if workflow_state.candidate_id and workflow_state.candidate_id != candidate.candidate_id:
        reasons.append("Workflow candidate_id does not match CandidateProfile.")

    if approval_record.job_id != job.job_id or documents.job_id != job.job_id:
        reasons.append("Approval or document job_id does not match the selected JobPosting.")
    if workflow_state.selected_job_id and workflow_state.selected_job_id != job.job_id:
        reasons.append("Workflow selected_job_id does not match the selected JobPosting.")

    if not approval_record.document_id or approval_record.document_id != documents.document_id:
        reasons.append("Approval document_id does not match GeneratedDocuments.")
    if (
        workflow_state.selected_document_id
        and workflow_state.selected_document_id != documents.document_id
    ):
        reasons.append("Workflow selected_document_id does not match GeneratedDocuments.")

    if approval_record.content_version != documents.content_version:
        reasons.append("Approval content_version does not match current GeneratedDocuments version.")
    if (
        workflow_state.selected_document_version
        and workflow_state.selected_document_version != documents.content_version
    ):
        reasons.append("Workflow selected_document_version does not match current GeneratedDocuments version.")

    if documents.is_stale:
        reasons.append(
            f"Generated documents are marked stale: {documents.stale_reason or 'regeneration required'}."
        )
    else:
        docs_valid, stale_reason = check_document_validity(documents, candidate, job)
        if not docs_valid:
            reasons.append(f"Generated documents are no longer valid: {stale_reason}")

    return ApprovalValidationResult(
        is_valid=len(reasons) == 0,
        reasons=reasons,
        approval_record=approval_record,
    )


def require_valid_approval(
    *,
    workflow_state: WorkflowState | None,
    candidate: CandidateProfile | None,
    job: JobPosting | None,
    documents: GeneratedDocuments | None,
    approval_record: ApprovalRecord | None,
) -> ApprovalRecord:
    """Validate approval in backend and raise ApprovalValidationError if any check fails."""
    result = validate_approval_for_submission(
        workflow_state=workflow_state,
        candidate=candidate,
        job=job,
        documents=documents,
        approval_record=approval_record,
    )
    if not result.is_valid or result.approval_record is None:
        raise ApprovalValidationError("; ".join(result.reasons))
    return result.approval_record
