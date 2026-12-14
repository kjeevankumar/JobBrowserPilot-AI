"""SQLite-backed application tracking, submission attempt audit logs, and JSON migration."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

from config.settings import Settings, load_settings
from schemas.application import (
    ApplicationStatus,
    ApprovalRecord,
    GeneratedDocuments,
    SubmissionStatus,
)
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
from schemas.workflow import WorkflowState
from services.database import DatabaseError, DatabaseManager
from services.document_service import (
    DocumentDraftRecord,
    compute_candidate_fingerprint,
)

logger = logging.getLogger("browserpilot.application_tracker")


class SubmissionConfirmation(BaseModel):
    """Explicit final human confirmation bound to exact job, approval, and document version."""

    confirmation_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    candidate_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    company: str | None = None
    job_title: str = Field(min_length=1)
    job_url: str | None = None
    submission_method: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    content_version: str = Field(min_length=1)
    approval_id: str = Field(min_length=1)
    candidate_fingerprint: str = Field(min_length=1)
    job_fingerprint: str = Field(min_length=1)
    confirmed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    is_confirmed: bool = True


class SubmissionAttemptRecord(BaseModel):
    """Audit record for a single submission attempt."""

    attempt_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    application_id: str = Field(min_length=1)
    workflow_id: str | None = None
    job_id: str = Field(min_length=1)
    document_id: str | None = None
    content_version: str | None = None
    approval_id: str | None = None
    confirmation_id: str = Field(min_length=1)
    submission_method: str = Field(min_length=1)
    result_status: SubmissionStatus = SubmissionStatus.NOT_STARTED
    error_category: str | None = None
    error_message: str | None = None
    provider_confirmation: str | None = None
    attempted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TrackedApplication(BaseModel):
    """Application tracker row stored in SQLite."""

    application_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1)
    candidate_id: str = Field(min_length=1)
    workflow_id: str | None = None
    job_id: str = Field(min_length=1)
    job_title: str = Field(min_length=1)
    company: str | None = None
    job_url: str | None = None
    job_source: str = "manual"
    is_sample: bool = False
    status: ApplicationStatus = ApplicationStatus.SAVED
    match_score: float | None = None
    approved_document_id: str | None = None
    approved_document_version: str | None = None
    approval_id: str | None = None
    approval_timestamp: datetime | None = None
    submission_timestamp: datetime | None = None
    submission_method: str = "manual_handoff"
    last_error_category: str | None = None
    last_error_message: str | None = None
    notes: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ApplicationStatusHistoryItem(BaseModel):
    """Single immutable status transition entry for an application."""

    history_id: int | None = None
    application_id: str
    previous_status: ApplicationStatus | None = None
    new_status: ApplicationStatus
    changed_by: str
    note: str = ""
    changed_at: datetime


class MigrationReport(BaseModel):
    """Outcome summary from migrating legacy JSON records into SQLite."""

    migrated_candidates: int = 0
    migrated_workflows: int = 0
    migrated_documents: int = 0
    migrated_approvals: int = 0
    migrated_applications: int = 0
    skipped_count: int = 0
    failed_records: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _is_newer_or_missing(existing_updated_raw: str | None, incoming_dt: datetime) -> bool:
    if not existing_updated_raw:
        return True
    existing_dt = _parse_dt(existing_updated_raw)
    if existing_dt is None:
        return True
    inc = incoming_dt if incoming_dt.tzinfo else incoming_dt.replace(tzinfo=timezone.utc)
    return inc > existing_dt


class ApplicationTracker:
    """SQLite persistence and audit service for candidates, approvals, submissions, and applications."""

    def __init__(
        self,
        db_manager: DatabaseManager | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or load_settings()
        self._db = db_manager or DatabaseManager(settings=self._settings)
        self._db.initialize()

    @property
    def db(self) -> DatabaseManager:
        return self._db

    def upsert_candidate(
        self,
        candidate: CandidateProfile,
        *,
        only_if_newer: bool = False,
    ) -> bool:
        """Persist non-sensitive candidate summary metadata into SQLite."""
        now = datetime.now(timezone.utc)
        updated_dt = candidate.verified_at or now
        created_iso = now.isoformat()
        updated_iso = updated_dt.isoformat()
        fp = compute_candidate_fingerprint(candidate)

        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT updated_at FROM candidates WHERE candidate_id = ?",
                (candidate.candidate_id,),
            ).fetchone()
            if existing is not None:
                if only_if_newer and not _is_newer_or_missing(existing["updated_at"], updated_dt):
                    return False
                conn.execute(
                    """
                    UPDATE candidates
                    SET full_name = ?, target_role = ?, preferred_location = ?,
                        experience_years = ?, source_resume_filename = ?,
                        is_verified = ?, verified_at = ?, profile_fingerprint = ?,
                        updated_at = ?
                    WHERE candidate_id = ?
                    """,
                    (
                        candidate.full_name,
                        candidate.target_role,
                        candidate.preferred_location,
                        candidate.experience_years,
                        candidate.source_resume_filename,
                        1 if candidate.is_verified else 0,
                        candidate.verified_at.isoformat() if candidate.verified_at else None,
                        fp,
                        updated_iso,
                        candidate.candidate_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO candidates (
                        candidate_id, full_name, target_role, preferred_location,
                        experience_years, source_resume_filename, is_verified,
                        verified_at, profile_fingerprint, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        candidate.candidate_id,
                        candidate.full_name,
                        candidate.target_role,
                        candidate.preferred_location,
                        candidate.experience_years,
                        candidate.source_resume_filename,
                        1 if candidate.is_verified else 0,
                        candidate.verified_at.isoformat() if candidate.verified_at else None,
                        fp,
                        created_iso,
                        updated_iso,
                    ),
                )
        return True

    def upsert_workflow(
        self,
        state: WorkflowState,
        *,
        only_if_newer: bool = False,
    ) -> bool:
        """Persist WorkflowState into SQLite."""
        state_json = state.model_dump_json()
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT updated_at FROM workflows WHERE workflow_id = ?",
                (state.workflow_id,),
            ).fetchone()
            cand_id = state.candidate_id
            if cand_id is not None:
                cand_exists = conn.execute(
                    "SELECT 1 FROM candidates WHERE candidate_id = ?",
                    (cand_id,),
                ).fetchone()
                if cand_exists is None:
                    cand_id = None

            if existing is not None:
                if only_if_newer and not _is_newer_or_missing(existing["updated_at"], state.updated_at):
                    return False
                conn.execute(
                    """
                    UPDATE workflows
                    SET candidate_id = ?, current_stage = ?, workflow_status = ?,
                        selected_job_id = ?, selected_document_id = ?,
                        selected_document_version = ?, approval_id = ?,
                        approval_granted = ?, application_id = ?, failed_stage = ?,
                        error_category = ?, error_message = ?, retry_count = ?,
                        progress_percent = ?, progress_message = ?, state_json = ?,
                        updated_at = ?
                    WHERE workflow_id = ?
                    """,
                    (
                        cand_id,
                        state.current_stage.value,
                        state.workflow_status.value,
                        state.selected_job_id,
                        state.selected_document_id,
                        state.selected_document_version,
                        state.approval_id,
                        1 if state.approval_granted else 0,
                        state.application_id,
                        state.failed_stage.value if state.failed_stage else None,
                        state.error_category,
                        state.error_message,
                        state.retry_count,
                        state.progress_percent,
                        state.progress_message,
                        state_json,
                        state.updated_at.isoformat(),
                        state.workflow_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO workflows (
                        workflow_id, candidate_id, current_stage, workflow_status,
                        selected_job_id, selected_document_id, selected_document_version,
                        approval_id, approval_granted, application_id, failed_stage,
                        error_category, error_message, retry_count, progress_percent,
                        progress_message, state_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        state.workflow_id,
                        cand_id,
                        state.current_stage.value,
                        state.workflow_status.value,
                        state.selected_job_id,
                        state.selected_document_id,
                        state.selected_document_version,
                        state.approval_id,
                        1 if state.approval_granted else 0,
                        state.application_id,
                        state.failed_stage.value if state.failed_stage else None,
                        state.error_category,
                        state.error_message,
                        state.retry_count,
                        state.progress_percent,
                        state.progress_message,
                        state_json,
                        state.created_at.isoformat(),
                        state.updated_at.isoformat(),
                    ),
                )
        return True

    def upsert_generated_documents(
        self,
        docs: GeneratedDocuments,
        *,
        candidate_id: str | None = None,
        only_if_newer: bool = False,
    ) -> bool:
        """Persist GeneratedDocuments metadata into SQLite."""
        resolved_cand_id = docs.candidate_id or candidate_id
        if not resolved_cand_id:
            raise ValueError("candidate_id is required to store generated_documents.")
        meta_json = docs.model_dump_json()

        with self._db.transaction() as conn:
            cand_exists = conn.execute(
                "SELECT 1 FROM candidates WHERE candidate_id = ?",
                (resolved_cand_id,),
            ).fetchone()
            if cand_exists is None:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    INSERT INTO candidates (
                        candidate_id, source_resume_filename, is_verified, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (resolved_cand_id, "migrated_reference", 0, now_iso, now_iso),
                )

            existing = conn.execute(
                "SELECT updated_at FROM generated_documents WHERE document_id = ?",
                (docs.document_id,),
            ).fetchone()
            if existing is not None:
                if only_if_newer and not _is_newer_or_missing(existing["updated_at"], docs.updated_at):
                    return False
                conn.execute(
                    """
                    UPDATE generated_documents
                    SET candidate_id = ?, job_id = ?, content_version = ?,
                        candidate_fingerprint = ?, job_fingerprint = ?,
                        tailored_resume_path = ?, cover_letter_path = ?,
                        approval_status = ?, is_stale = ?, stale_reason = ?,
                        metadata_json = ?, updated_at = ?
                    WHERE document_id = ?
                    """,
                    (
                        resolved_cand_id,
                        docs.job_id,
                        docs.content_version,
                        docs.candidate_fingerprint,
                        docs.job_fingerprint,
                        docs.tailored_resume_path,
                        docs.cover_letter_path,
                        docs.approval_status.value,
                        1 if docs.is_stale else 0,
                        docs.stale_reason,
                        meta_json,
                        docs.updated_at.isoformat(),
                        docs.document_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO generated_documents (
                        document_id, candidate_id, job_id, content_version,
                        candidate_fingerprint, job_fingerprint, tailored_resume_path,
                        cover_letter_path, approval_status, is_stale, stale_reason,
                        metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        docs.document_id,
                        resolved_cand_id,
                        docs.job_id,
                        docs.content_version,
                        docs.candidate_fingerprint,
                        docs.job_fingerprint,
                        docs.tailored_resume_path,
                        docs.cover_letter_path,
                        docs.approval_status.value,
                        1 if docs.is_stale else 0,
                        docs.stale_reason,
                        meta_json,
                        docs.created_at.isoformat(),
                        docs.updated_at.isoformat(),
                    ),
                )
        return True

    def upsert_approval_record(
        self,
        record: ApprovalRecord,
        *,
        only_if_newer: bool = False,
    ) -> bool:
        """Persist an ApprovalRecord into SQLite."""
        updated_dt = record.decided_at or datetime.now(timezone.utc)
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._db.transaction() as conn:
            cand_exists = conn.execute(
                "SELECT 1 FROM candidates WHERE candidate_id = ?",
                (record.candidate_id,),
            ).fetchone()
            if cand_exists is None:
                conn.execute(
                    """
                    INSERT INTO candidates (
                        candidate_id, source_resume_filename, is_verified, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (record.candidate_id, "migrated_reference", 0, now_iso, now_iso),
                )

            wf_id = record.workflow_id
            if wf_id is not None:
                wf_exists = conn.execute(
                    "SELECT 1 FROM workflows WHERE workflow_id = ?",
                    (wf_id,),
                ).fetchone()
                if wf_exists is None:
                    wf_id = None

            doc_id = record.document_id
            if doc_id is not None:
                doc_exists = conn.execute(
                    "SELECT 1 FROM generated_documents WHERE document_id = ?",
                    (doc_id,),
                ).fetchone()
                if doc_exists is None:
                    doc_id = None

            existing = conn.execute(
                "SELECT updated_at FROM approval_records WHERE approval_id = ?",
                (record.approval_id,),
            ).fetchone()
            if existing is not None:
                if only_if_newer and not _is_newer_or_missing(existing["updated_at"], updated_dt):
                    return False
                conn.execute(
                    """
                    UPDATE approval_records
                    SET workflow_id = ?, candidate_id = ?, job_id = ?, document_id = ?,
                        content_version = ?, decision = ?, reviewer_notes = ?,
                        invalidation_reason = ?, decided_at = ?, updated_at = ?
                    WHERE approval_id = ?
                    """,
                    (
                        wf_id,
                        record.candidate_id,
                        record.job_id,
                        doc_id,
                        record.content_version,
                        record.decision.value,
                        record.reviewer_notes,
                        record.invalidation_reason,
                        record.decided_at.isoformat() if record.decided_at else None,
                        updated_dt.isoformat(),
                        record.approval_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO approval_records (
                        approval_id, workflow_id, candidate_id, job_id, document_id,
                        content_version, decision, reviewer_notes, invalidation_reason,
                        decided_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.approval_id,
                        wf_id,
                        record.candidate_id,
                        record.job_id,
                        doc_id,
                        record.content_version,
                        record.decision.value,
                        record.reviewer_notes,
                        record.invalidation_reason,
                        record.decided_at.isoformat() if record.decided_at else None,
                        now_iso,
                        updated_dt.isoformat(),
                    ),
                )
        return True

    def create_or_get_application(
        self,
        *,
        candidate: CandidateProfile,
        job: JobPosting,
        workflow_id: str | None = None,
        documents: GeneratedDocuments | None = None,
        approval_record: ApprovalRecord | None = None,
        match_score: float | None = None,
        submission_method: str = "manual_handoff",
    ) -> TrackedApplication:
        """Return existing application row for (candidate, job) or insert a new SAVED row."""
        self.upsert_candidate(candidate)
        if documents is not None:
            self.upsert_generated_documents(documents, candidate_id=candidate.candidate_id)
        if approval_record is not None:
            self.upsert_approval_record(approval_record)

        existing = self.get_application_for_job(candidate.candidate_id, job.job_id)
        now = datetime.now(timezone.utc)
        if existing is not None:
            with self._db.transaction() as conn:
                wf_ref = workflow_id or existing.workflow_id
                if wf_ref is not None:
                    row = conn.execute(
                        "SELECT 1 FROM workflows WHERE workflow_id = ?", (wf_ref,)
                    ).fetchone()
                    if row is None:
                        wf_ref = None
                conn.execute(
                    """
                    UPDATE applications
                    SET workflow_id = COALESCE(?, workflow_id),
                        approved_document_id = COALESCE(?, approved_document_id),
                        approved_document_version = COALESCE(?, approved_document_version),
                        approval_id = COALESCE(?, approval_id),
                        approval_timestamp = COALESCE(?, approval_timestamp),
                        submission_method = ?,
                        updated_at = ?
                    WHERE application_id = ?
                    """,
                    (
                        wf_ref,
                        documents.document_id if documents else None,
                        documents.content_version if documents else None,
                        approval_record.approval_id if approval_record else None,
                        approval_record.decided_at.isoformat()
                        if approval_record and approval_record.decided_at
                        else None,
                        submission_method,
                        now.isoformat(),
                        existing.application_id,
                    ),
                )
            refreshed = self.get_application(existing.application_id)
            assert refreshed is not None
            return refreshed

        app = TrackedApplication(
            candidate_id=candidate.candidate_id,
            workflow_id=workflow_id,
            job_id=job.job_id,
            job_title=job.title,
            company=job.company,
            job_url=job.job_url,
            job_source=job.source.value,
            is_sample=job.is_sample,
            status=ApplicationStatus.SAVED,
            match_score=match_score,
            approved_document_id=documents.document_id if documents else None,
            approved_document_version=documents.content_version if documents else None,
            approval_id=approval_record.approval_id if approval_record else None,
            approval_timestamp=approval_record.decided_at if approval_record else None,
            submission_method=submission_method,
            created_at=now,
            updated_at=now,
        )

        with self._db.transaction() as conn:
            wf_ref = app.workflow_id
            if wf_ref is not None:
                if conn.execute("SELECT 1 FROM workflows WHERE workflow_id = ?", (wf_ref,)).fetchone() is None:
                    wf_ref = None
            conn.execute(
                """
                INSERT INTO applications (
                    application_id, candidate_id, workflow_id, job_id, job_title,
                    company, job_url, job_source, is_sample, status, match_score,
                    approved_document_id, approved_document_version, approval_id,
                    approval_timestamp, submission_timestamp, submission_method,
                    last_error_category, last_error_message, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    app.application_id,
                    app.candidate_id,
                    wf_ref,
                    app.job_id,
                    app.job_title,
                    app.company,
                    app.job_url,
                    app.job_source,
                    1 if app.is_sample else 0,
                    app.status.value,
                    app.match_score,
                    app.approved_document_id,
                    app.approved_document_version,
                    app.approval_id,
                    app.approval_timestamp.isoformat() if app.approval_timestamp else None,
                    None,
                    app.submission_method,
                    None,
                    None,
                    app.notes,
                    app.created_at.isoformat(),
                    app.updated_at.isoformat(),
                ),
            )
            conn.execute(
                """
                INSERT INTO application_status_history (
                    application_id, previous_status, new_status, changed_by, note, changed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    app.application_id,
                    None,
                    app.status.value,
                    "system",
                    "Application record created",
                    now.isoformat(),
                ),
            )
        return app

    def update_application_status(
        self,
        application_id: str,
        new_status: ApplicationStatus,
        *,
        changed_by: str = "candidate",
        note: str = "",
        submission_timestamp: datetime | None = None,
        submission_method: str | None = None,
        error_category: str | None = None,
        error_message: str | None = None,
    ) -> TrackedApplication:
        """Update application status and append an audit row inside a single transaction."""
        now = datetime.now(timezone.utc)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM applications WHERE application_id = ?",
                (application_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Application '{application_id}' not found.")

            prev_status = row["status"]
            sub_ts_iso = (
                submission_timestamp.isoformat()
                if submission_timestamp
                else row["submission_timestamp"]
            )
            method_val = submission_method or row["submission_method"]
            notes_val = note if note else row["notes"]

            conn.execute(
                """
                UPDATE applications
                SET status = ?, submission_timestamp = ?, submission_method = ?,
                    last_error_category = ?, last_error_message = ?, notes = ?, updated_at = ?
                WHERE application_id = ?
                """,
                (
                    new_status.value,
                    sub_ts_iso,
                    method_val,
                    error_category,
                    error_message,
                    notes_val,
                    now.isoformat(),
                    application_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO application_status_history (
                    application_id, previous_status, new_status, changed_by, note, changed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    application_id,
                    prev_status,
                    new_status.value,
                    changed_by,
                    note.strip(),
                    now.isoformat(),
                ),
            )

        updated = self.get_application(application_id)
        assert updated is not None
        return updated

    def record_submission_attempt(self, attempt: SubmissionAttemptRecord) -> SubmissionAttemptRecord:
        """Persist a submission attempt record in SQLite."""
        with self._db.transaction() as conn:
            wf_ref = attempt.workflow_id
            if wf_ref is not None:
                if conn.execute("SELECT 1 FROM workflows WHERE workflow_id = ?", (wf_ref,)).fetchone() is None:
                    wf_ref = None
            conn.execute(
                """
                INSERT INTO submission_attempts (
                    attempt_id, application_id, workflow_id, job_id, document_id,
                    content_version, approval_id, confirmation_id, submission_method,
                    result_status, error_category, error_message, provider_confirmation,
                    attempted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt.attempt_id,
                    attempt.application_id,
                    wf_ref,
                    attempt.job_id,
                    attempt.document_id,
                    attempt.content_version,
                    attempt.approval_id,
                    attempt.confirmation_id,
                    attempt.submission_method,
                    attempt.result_status.value,
                    attempt.error_category,
                    attempt.error_message,
                    attempt.provider_confirmation,
                    attempt.attempted_at.isoformat(),
                    attempt.updated_at.isoformat(),
                ),
            )
        logger.info(
            "Recorded submission attempt id='%s' app='%s' method='%s' status='%s'.",
            attempt.attempt_id,
            attempt.application_id,
            attempt.submission_method,
            attempt.result_status.value,
        )
        return attempt

    def reconcile_uncertain_attempt(
        self,
        attempt_id: str,
        *,
        resolved_status: SubmissionStatus,
        note: str = "",
        provider_confirmation: str | None = None,
        changed_by: str = "candidate",
    ) -> SubmissionAttemptRecord:
        """Manually reconcile an UNKNOWN submission attempt to SUBMITTED or FAILED."""
        if resolved_status not in {SubmissionStatus.SUBMITTED, SubmissionStatus.FAILED}:
            raise ValueError("Uncertain attempts can only be reconciled to SUBMITTED or FAILED.")

        now = datetime.now(timezone.utc)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM submission_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Submission attempt '{attempt_id}' not found.")

            conn.execute(
                """
                UPDATE submission_attempts
                SET result_status = ?, provider_confirmation = COALESCE(?, provider_confirmation),
                    error_category = ?, updated_at = ?
                WHERE attempt_id = ?
                """,
                (
                    resolved_status.value,
                    provider_confirmation,
                    None if resolved_status == SubmissionStatus.SUBMITTED else "reconciled_failed",
                    now.isoformat(),
                    attempt_id,
                ),
            )
            app_id = row["application_id"]

        new_app_status = (
            ApplicationStatus.SUBMITTED
            if resolved_status == SubmissionStatus.SUBMITTED
            else ApplicationStatus.ERROR
        )
        self.update_application_status(
            app_id,
            new_app_status,
            changed_by=changed_by,
            note=note or f"Reconciled uncertain attempt {attempt_id} as {resolved_status.value}",
            submission_timestamp=now if resolved_status == SubmissionStatus.SUBMITTED else None,
        )

        attempts = self.get_submission_attempts(app_id)
        for att in attempts:
            if att.attempt_id == attempt_id:
                return att
        raise RuntimeError("Reconciled attempt disappeared unexpectedly.")

    def has_blocking_prior_attempt(
        self,
        application_id: str,
    ) -> tuple[bool, SubmissionAttemptRecord | None]:
        """Return True if a prior attempt is SUBMITTED or UNKNOWN (preventing duplicate submits)."""
        attempts = self.get_submission_attempts(application_id)
        for attempt in attempts:
            if attempt.result_status in {SubmissionStatus.SUBMITTED, SubmissionStatus.UNKNOWN}:
                return True, attempt
        return False, None

    def _row_to_application(self, row) -> TrackedApplication:
        return TrackedApplication(
            application_id=row["application_id"],
            candidate_id=row["candidate_id"],
            workflow_id=row["workflow_id"],
            job_id=row["job_id"],
            job_title=row["job_title"],
            company=row["company"],
            job_url=row["job_url"],
            job_source=row["job_source"],
            is_sample=bool(row["is_sample"]),
            status=ApplicationStatus(row["status"]),
            match_score=row["match_score"],
            approved_document_id=row["approved_document_id"],
            approved_document_version=row["approved_document_version"],
            approval_id=row["approval_id"],
            approval_timestamp=_parse_dt(row["approval_timestamp"]),
            submission_timestamp=_parse_dt(row["submission_timestamp"]),
            submission_method=row["submission_method"],
            last_error_category=row["last_error_category"],
            last_error_message=row["last_error_message"],
            notes=row["notes"] or "",
            created_at=_parse_dt(row["created_at"]) or datetime.now(timezone.utc),
            updated_at=_parse_dt(row["updated_at"]) or datetime.now(timezone.utc),
        )

    def get_application(self, application_id: str) -> TrackedApplication | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM applications WHERE application_id = ?",
                (application_id,),
            ).fetchone()
            return self._row_to_application(row) if row is not None else None

    def get_application_for_job(self, candidate_id: str, job_id: str) -> TrackedApplication | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM applications WHERE candidate_id = ? AND job_id = ?",
                (candidate_id, job_id),
            ).fetchone()
            return self._row_to_application(row) if row is not None else None

    def list_applications(self, candidate_id: str | None = None) -> list[TrackedApplication]:
        with self._db.transaction() as conn:
            if candidate_id:
                rows = conn.execute(
                    "SELECT * FROM applications WHERE candidate_id = ? ORDER BY updated_at DESC",
                    (candidate_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM applications ORDER BY updated_at DESC"
                ).fetchall()
            return [self._row_to_application(r) for r in rows]

    def get_submission_attempts(self, application_id: str) -> list[SubmissionAttemptRecord]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM submission_attempts WHERE application_id = ? ORDER BY attempted_at DESC",
                (application_id,),
            ).fetchall()
            return [
                SubmissionAttemptRecord(
                    attempt_id=r["attempt_id"],
                    application_id=r["application_id"],
                    workflow_id=r["workflow_id"],
                    job_id=r["job_id"],
                    document_id=r["document_id"],
                    content_version=r["content_version"],
                    approval_id=r["approval_id"],
                    confirmation_id=r["confirmation_id"],
                    submission_method=r["submission_method"],
                    result_status=SubmissionStatus(r["result_status"]),
                    error_category=r["error_category"],
                    error_message=r["error_message"],
                    provider_confirmation=r["provider_confirmation"],
                    attempted_at=_parse_dt(r["attempted_at"]) or datetime.now(timezone.utc),
                    updated_at=_parse_dt(r["updated_at"]) or datetime.now(timezone.utc),
                )
                for r in rows
            ]

    def get_status_history(self, application_id: str) -> list[ApplicationStatusHistoryItem]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM application_status_history WHERE application_id = ? ORDER BY history_id ASC",
                (application_id,),
            ).fetchall()
            return [
                ApplicationStatusHistoryItem(
                    history_id=r["history_id"],
                    application_id=r["application_id"],
                    previous_status=(
                        ApplicationStatus(r["previous_status"]) if r["previous_status"] else None
                    ),
                    new_status=ApplicationStatus(r["new_status"]),
                    changed_by=r["changed_by"],
                    note=r["note"] or "",
                    changed_at=_parse_dt(r["changed_at"]) or datetime.now(timezone.utc),
                )
                for r in rows
            ]

    def load_workflow_from_db(self, workflow_id: str) -> WorkflowState | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT state_json FROM workflows WHERE workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            if row is None:
                return None
            try:
                return WorkflowState.model_validate_json(row["state_json"])
            except ValidationError as exc:
                raise DatabaseError(f"Corrupt workflow payload in database: {exc}") from exc

    def migrate_json_records(self, data_root: Path | None = None) -> MigrationReport:
        """Safely and idempotently migrate existing Phase 3–8 JSON records to SQLite."""
        root = data_root or (self._settings.project_root / "data")
        report = MigrationReport()

        # 1. Candidates
        cand_dir = root / "candidate_profiles"
        if cand_dir.is_dir():
            for path in sorted(cand_dir.glob("*.json")):
                if path.name == "confirmed_candidate_profile.json":
                    continue
                try:
                    cand = CandidateProfile.model_validate_json(path.read_text(encoding="utf-8"))
                    if self.upsert_candidate(cand, only_if_newer=True):
                        report.migrated_candidates += 1
                    else:
                        report.skipped_count += 1
                except Exception as exc:
                    report.failed_records.append(f"{path.name}: {exc}")

        # 2. Workflows
        wf_dir = root / "workflows"
        if wf_dir.is_dir():
            for path in sorted(wf_dir.glob("*.json")):
                if path.name == "latest_workflow.json":
                    continue
                try:
                    wf = WorkflowState.model_validate_json(path.read_text(encoding="utf-8"))
                    if self.upsert_workflow(wf, only_if_newer=True):
                        report.migrated_workflows += 1
                    else:
                        report.skipped_count += 1
                except Exception as exc:
                    report.failed_records.append(f"{path.name}: {exc}")

        # 3. Generated Documents
        docs_dir = root / "generated_documents"
        if docs_dir.is_dir():
            for path in sorted(docs_dir.glob("*_docs.json")):
                try:
                    bundle = DocumentDraftRecord.model_validate_json(path.read_text(encoding="utf-8"))
                    if not bundle.documents.candidate_id:
                        report.skipped_count += 1
                        report.warnings.append(f"Skipped {path.name}: missing candidate_id.")
                        continue
                    if self.upsert_generated_documents(bundle.documents, only_if_newer=True):
                        report.migrated_documents += 1
                    else:
                        report.skipped_count += 1
                except Exception as exc:
                    report.failed_records.append(f"{path.name}: {exc}")

        # 4. Approvals
        app_dir = root / "approvals"
        if app_dir.is_dir():
            for path in sorted(app_dir.glob("*.json")):
                if path.name == "latest_approval.json" or path.name.startswith("wf_"):
                    continue
                try:
                    rec = ApprovalRecord.model_validate_json(path.read_text(encoding="utf-8"))
                    if self.upsert_approval_record(rec, only_if_newer=True):
                        report.migrated_approvals += 1
                    else:
                        report.skipped_count += 1
                except Exception as exc:
                    report.failed_records.append(f"{path.name}: {exc}")

        # 5. Optional legacy applications JSON
        apps_dir = root / "applications"
        if apps_dir.is_dir():
            for path in sorted(apps_dir.glob("*.json")):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    tracked = TrackedApplication.model_validate(raw)
                    with self._db.transaction() as conn:
                        existing = conn.execute(
                            "SELECT updated_at FROM applications WHERE application_id = ?",
                            (tracked.application_id,),
                        ).fetchone()
                        if existing is not None and not _is_newer_or_missing(
                            existing["updated_at"], tracked.updated_at
                        ):
                            report.skipped_count += 1
                            continue
                        if existing is None:
                            if conn.execute(
                                "SELECT 1 FROM candidates WHERE candidate_id = ?",
                                (tracked.candidate_id,),
                            ).fetchone() is None:
                                now_iso = datetime.now(timezone.utc).isoformat()
                                conn.execute(
                                    "INSERT INTO candidates (candidate_id, source_resume_filename, is_verified, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                                    (tracked.candidate_id, "migrated_reference", 0, now_iso, now_iso),
                                )
                            conn.execute(
                                """
                                INSERT INTO applications (
                                    application_id, candidate_id, workflow_id, job_id, job_title,
                                    company, job_url, job_source, is_sample, status, match_score,
                                    approved_document_id, approved_document_version, approval_id,
                                    approval_timestamp, submission_timestamp, submission_method,
                                    last_error_category, last_error_message, notes, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    tracked.application_id,
                                    tracked.candidate_id,
                                    None,
                                    tracked.job_id,
                                    tracked.job_title,
                                    tracked.company,
                                    tracked.job_url,
                                    tracked.job_source,
                                    1 if tracked.is_sample else 0,
                                    tracked.status.value,
                                    tracked.match_score,
                                    None,
                                    tracked.approved_document_version,
                                    None,
                                    tracked.approval_timestamp.isoformat()
                                    if tracked.approval_timestamp
                                    else None,
                                    tracked.submission_timestamp.isoformat()
                                    if tracked.submission_timestamp
                                    else None,
                                    tracked.submission_method,
                                    tracked.last_error_category,
                                    tracked.last_error_message,
                                    tracked.notes,
                                    tracked.created_at.isoformat(),
                                    tracked.updated_at.isoformat(),
                                ),
                            )
                            conn.execute(
                                """
                                INSERT INTO application_status_history (
                                    application_id, previous_status, new_status, changed_by, note, changed_at
                                ) VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    tracked.application_id,
                                    None,
                                    tracked.status.value,
                                    "migration",
                                    "Migrated from JSON backup",
                                    datetime.now(timezone.utc).isoformat(),
                                ),
                            )
                            report.migrated_applications += 1
                except Exception as exc:
                    report.failed_records.append(f"{path.name}: {exc}")

        logger.info(
            "JSON migration finished: cand=%d wf=%d docs=%d approvals=%d apps=%d skipped=%d failed=%d.",
            report.migrated_candidates,
            report.migrated_workflows,
            report.migrated_documents,
            report.migrated_approvals,
            report.migrated_applications,
            report.skipped_count,
            len(report.failed_records),
        )
        return report
