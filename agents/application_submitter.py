"""Application Submission Agent: gated, provider-isolated submission and manual handoff."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from config.settings import Settings, load_settings
from schemas.application import (
    ApplicationStatus,
    ApprovalRecord,
    GeneratedDocuments,
    SubmissionStatus,
)
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
from schemas.workflow import WorkflowStage, WorkflowState
from services.application_tracker import (
    ApplicationTracker,
    SubmissionAttemptRecord,
    SubmissionConfirmation,
    TrackedApplication,
)
from services.approval_service import ApprovalValidationError, require_valid_approval
from services import document_service
from services.document_service import (
    check_document_validity,
    compute_candidate_fingerprint,
    compute_job_fingerprint,
    is_safe_generated_doc_path,
)
from services.job_sources import is_safe_public_url

logger = logging.getLogger("browserpilot.application_submitter")

_CAPTCHA_OR_AUTH_MARKERS = (
    "captcha",
    "recaptcha",
    "hcaptcha",
    "cf-turnstile",
    "verify you are human",
    "sign in",
    "log in",
    "password",
    "paywall",
    "access denied",
)


class SubmissionChannel(str, Enum):
    """Supported application submission channels."""

    OFFICIAL_API = "official_api"
    PLAYWRIGHT = "playwright"
    MANUAL_HANDOFF = "manual_handoff"


class AdapterOutcome(BaseModel):
    """Low-level result returned by a submission channel adapter."""

    status: SubmissionStatus
    provider_confirmation: str | None = None
    error_category: str | None = None
    error_message: str | None = None
    manual_handoff_url: str | None = None


class SubmissionExecutionResult(BaseModel):
    """Complete result returned by `ApplicationSubmissionAgent`."""

    status: SubmissionStatus
    attempt: SubmissionAttemptRecord | None = None
    application: TrackedApplication | None = None
    provider_confirmation: str | None = None
    manual_handoff_url: str | None = None
    approved_documents: list[str] = Field(default_factory=list)
    error_category: str | None = None
    error_message: str | None = None


def create_final_confirmation(
    *,
    candidate: CandidateProfile,
    job: JobPosting,
    documents: GeneratedDocuments,
    approval_record: ApprovalRecord,
    submission_method: str,
) -> SubmissionConfirmation:
    """Create a final confirmation snapshot bound to exact candidate, job, approval, and version."""
    return SubmissionConfirmation(
        candidate_id=candidate.candidate_id,
        job_id=job.job_id,
        company=job.company,
        job_title=job.title,
        job_url=job.job_url,
        submission_method=submission_method,
        document_id=documents.document_id,
        content_version=documents.content_version,
        approval_id=approval_record.approval_id,
        candidate_fingerprint=compute_candidate_fingerprint(candidate),
        job_fingerprint=compute_job_fingerprint(job),
        is_confirmed=True,
    )


def validate_submission_preconditions(
    *,
    workflow_state: WorkflowState | None,
    candidate: CandidateProfile | None,
    job: JobPosting | None,
    documents: GeneratedDocuments | None,
    approval_record: ApprovalRecord | None,
    confirmation: SubmissionConfirmation | None,
    allowed_docs_dir: Path | None = None,
    channel: SubmissionChannel | None = None,
) -> tuple[bool, str | None, str | None]:
    """Enforce all 10 pre-submission checks. Returns (ok, error_category, error_message)."""
    if workflow_state is None:
        return False, "invalid_workflow_state", "WorkflowState is missing."
    if workflow_state.current_stage not in {
        WorkflowStage.APPROVED,
        WorkflowStage.READY_TO_SUBMIT,
    }:
        return (
            False,
            "invalid_workflow_state",
            f"Workflow must be APPROVED or READY_TO_SUBMIT (current: {workflow_state.current_stage.value}).",
        )

    if candidate is None:
        return False, "missing_candidate", "CandidateProfile is missing."
    if not candidate.is_verified:
        return False, "unverified_candidate", "CandidateProfile is not verified."

    if job is None or not job.job_id or not job.title:
        return False, "missing_job", "Selected JobPosting is missing."

    raw_url = (job.job_url or "").strip()
    if raw_url:
        if not (raw_url.lower().startswith("http://") or raw_url.lower().startswith("https://")):
            return False, "invalid_job_url", "Selected job does not have a valid http(s) application URL."
    elif channel != SubmissionChannel.MANUAL_HANDOFF:
        return False, "invalid_job_url", "Selected job does not have a valid http(s) application URL."

    if documents is None:
        return False, "missing_documents", "GeneratedDocuments metadata is missing."

    for raw_doc_path in (documents.tailored_resume_path, documents.cover_letter_path):
        if raw_doc_path and not is_safe_generated_doc_path(raw_doc_path, allowed_dir=allowed_docs_dir):
            if Path(raw_doc_path).is_file() or Path(raw_doc_path).suffix.lower() != ".docx":
                return (
                    False,
                    "unsafe_document_path",
                    "Document path failed containment or .docx extension verification.",
                )

    has_existing_file = any(
        is_safe_generated_doc_path(p, allowed_dir=allowed_docs_dir)
        for p in (documents.tailored_resume_path, documents.cover_letter_path)
    )
    if not has_existing_file:
        return False, "missing_documents", "Generated resume/cover letter files were not found on disk."

    if documents.is_stale:
        return (
            False,
            "stale_documents",
            f"Generated documents are stale: {documents.stale_reason or 'regenerate required'}.",
        )
    docs_valid, stale_reason = check_document_validity(documents, candidate, job)
    if not docs_valid:
        return False, "stale_documents", f"Generated documents are outdated: {stale_reason}"

    try:
        require_valid_approval(
            workflow_state=workflow_state,
            candidate=candidate,
            job=job,
            documents=documents,
            approval_record=approval_record,
        )
    except ApprovalValidationError as exc:
        return False, "invalid_approval", str(exc)

    assert approval_record is not None
    if confirmation is None or not confirmation.is_confirmed:
        return (
            False,
            "missing_final_confirmation",
            "Explicit final human confirmation is required immediately before submission.",
        )

    if confirmation.candidate_id != candidate.candidate_id:
        return False, "confirmation_mismatch", "Final confirmation candidate_id mismatch."
    if confirmation.job_id != job.job_id:
        return False, "confirmation_mismatch", "Final confirmation job_id mismatch."
    if confirmation.document_id != documents.document_id:
        return False, "confirmation_mismatch", "Final confirmation document_id mismatch."
    if confirmation.content_version != documents.content_version:
        return False, "confirmation_mismatch", "Final confirmation content_version mismatch."
    if confirmation.approval_id != approval_record.approval_id:
        return False, "confirmation_mismatch", "Final confirmation approval_id mismatch."

    if confirmation.candidate_fingerprint != compute_candidate_fingerprint(candidate):
        return (
            False,
            "confirmation_invalidated",
            "Candidate profile changed after final confirmation; reconfirmation required.",
        )
    if confirmation.job_fingerprint != compute_job_fingerprint(job):
        return (
            False,
            "confirmation_invalidated",
            "Selected job details changed after final confirmation; reconfirmation required.",
        )

    return True, None, None


class OfficialAPISubmissionAdapter:
    """Submits via explicitly configured official application APIs (never guesses endpoints)."""

    def __init__(
        self,
        *,
        endpoint_resolver: Callable[[JobPosting], tuple[str, dict[str, str]] | None] | None = None,
        client: httpx.Client | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._endpoint_resolver = endpoint_resolver
        self._client = client
        self._timeout = timeout_seconds

    def submit(
        self,
        *,
        candidate: CandidateProfile,
        job: JobPosting,
        documents: GeneratedDocuments,
    ) -> AdapterOutcome:
        if self._endpoint_resolver is None:
            return AdapterOutcome(
                status=SubmissionStatus.MANUAL_HANDOFF,
                manual_handoff_url=job.job_url,
                error_category="official_api_unsupported",
                error_message="No authenticated official application API configured for this job; manual handoff required.",
            )

        resolved = self._endpoint_resolver(job)
        if resolved is None:
            return AdapterOutcome(
                status=SubmissionStatus.MANUAL_HANDOFF,
                manual_handoff_url=job.job_url,
                error_category="official_api_unsupported",
                error_message="Target job does not support official API submission; manual handoff required.",
            )

        endpoint_url, headers = resolved
        payload = {
            "candidate_id": candidate.candidate_id,
            "full_name": candidate.full_name,
            "email": candidate.email,
            "phone": candidate.phone,
            "job_id": job.job_id,
            "document_version": documents.content_version,
        }

        try:
            if self._client is not None:
                response = self._client.post(
                    endpoint_url, json=payload, headers=headers, timeout=self._timeout
                )
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.post(endpoint_url, json=payload, headers=headers)
        except httpx.TimeoutException:
            # Post-send timeout is uncertain — must NOT auto-retry without reconciliation
            return AdapterOutcome(
                status=SubmissionStatus.UNKNOWN,
                error_category="api_timeout_uncertain",
                error_message="Official API request timed out after dispatch; submission state is UNKNOWN.",
            )
        except httpx.RequestError:
            return AdapterOutcome(
                status=SubmissionStatus.FAILED,
                error_category="network_error",
                error_message="Network error before receiving official API response.",
            )

        if response.status_code in {401, 403}:
            return AdapterOutcome(
                status=SubmissionStatus.FAILED,
                error_category="auth_rejected",
                error_message=f"Official API rejected credentials (HTTP {response.status_code}).",
            )
        if response.status_code == 429:
            return AdapterOutcome(
                status=SubmissionStatus.FAILED,
                error_category="rate_limited",
                error_message="Official API rate limit exceeded (HTTP 429).",
            )
        if response.status_code >= 500:
            return AdapterOutcome(
                status=SubmissionStatus.UNKNOWN,
                error_category="server_error_uncertain",
                error_message=f"Official API returned HTTP {response.status_code}; outcome is UNKNOWN.",
            )
        if response.status_code >= 400:
            return AdapterOutcome(
                status=SubmissionStatus.FAILED,
                error_category="provider_rejected",
                error_message=f"Official API rejected submission (HTTP {response.status_code}).",
            )

        try:
            data = response.json()
        except ValueError:
            return AdapterOutcome(
                status=SubmissionStatus.UNKNOWN,
                error_category="missing_confirmation_evidence",
                error_message="HTTP 2xx received without parseable JSON confirmation; outcome is UNKNOWN.",
            )

        conf_id = None
        if isinstance(data, dict):
            conf_id = data.get("confirmation_id") or data.get("id") or data.get("application_id")
            confirmed_flag = str(data.get("status", "")).lower() in {"submitted", "confirmed", "ok", "accepted"}
            if conf_id or confirmed_flag:
                return AdapterOutcome(
                    status=SubmissionStatus.SUBMITTED,
                    provider_confirmation=str(conf_id or "confirmed"),
                )

        return AdapterOutcome(
            status=SubmissionStatus.UNKNOWN,
            error_category="missing_confirmation_evidence",
            error_message="Provider response lacked explicit confirmation evidence; status is UNKNOWN.",
        )


class PlaywrightSubmissionAdapter:
    """Permitted-domain browser submission adapter with strict anti-bypass & anti-guessing guards."""

    def __init__(
        self,
        *,
        permitted_domains: set[str] | None = None,
        flow_handler: Callable[[CandidateProfile, JobPosting, GeneratedDocuments], AdapterOutcome] | None = None,
    ) -> None:
        self._permitted_domains = {d.lower() for d in (permitted_domains or set()) if d.strip()}
        self._flow_handler = flow_handler

    def is_domain_permitted(self, job_url: str) -> bool:
        host = (urlparse(job_url).hostname or "").lower()
        return any(host == dom or host.endswith(f".{dom}") for dom in self._permitted_domains)

    def submit(
        self,
        *,
        candidate: CandidateProfile,
        job: JobPosting,
        documents: GeneratedDocuments,
    ) -> AdapterOutcome:
        if not job.job_url or not self.is_domain_permitted(job.job_url):
            return AdapterOutcome(
                status=SubmissionStatus.MANUAL_HANDOFF,
                manual_handoff_url=job.job_url,
                error_category="playwright_domain_not_permitted",
                error_message="Playwright automation is not permitted for this domain; manual handoff required.",
            )

        safe_ok, safe_err = is_safe_public_url(
            job.job_url, resolve_dns=(self._flow_handler is None)
        )
        if not safe_ok:
            return AdapterOutcome(
                status=SubmissionStatus.MANUAL_HANDOFF,
                manual_handoff_url=job.job_url,
                error_category="unsafe_target_url",
                error_message=safe_err or "Target URL failed public safety check.",
            )

        if self._flow_handler is not None:
            return self._flow_handler(candidate, job, documents)

        # Real Playwright inspection: open permitted URL, check for CAPTCHA/login gates, never bypass
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    page.set_default_timeout(15000)
                    page.goto(job.job_url, wait_until="domcontentloaded")
                    visible_text = (page.inner_text("body") or "").lower()
                    if any(marker in visible_text for marker in _CAPTCHA_OR_AUTH_MARKERS):
                        return AdapterOutcome(
                            status=SubmissionStatus.MANUAL_HANDOFF,
                            manual_handoff_url=job.job_url,
                            error_category="captcha_or_auth_gate_detected",
                            error_message="Detected CAPTCHA, authentication, or access gate; manual submission required.",
                        )
                    return AdapterOutcome(
                        status=SubmissionStatus.MANUAL_HANDOFF,
                        manual_handoff_url=job.job_url,
                        error_category="form_mapping_requires_human",
                        error_message="Automated form schema not pre-verified for this page; manual handoff required.",
                    )
                finally:
                    browser.close()
        except Exception as exc:
            logger.warning("Playwright execution fell back to manual handoff (%s).", type(exc).__name__)
            return AdapterOutcome(
                status=SubmissionStatus.MANUAL_HANDOFF,
                manual_handoff_url=job.job_url,
                error_category="playwright_unavailable",
                error_message="Browser automation could not complete safely; manual handoff required.",
            )


class ManualHandoffAdapter:
    """Provides safe manual submission handoff with official URL and approved documents."""

    def submit(self, *, job: JobPosting) -> AdapterOutcome:
        return AdapterOutcome(
            status=SubmissionStatus.MANUAL_HANDOFF,
            manual_handoff_url=job.job_url,
        )


class ApplicationSubmissionAgent:
    """Coordinates precondition checks, duplicate/uncertain protection, and channel adapters."""

    def __init__(
        self,
        *,
        tracker: ApplicationTracker | None = None,
        official_api_adapter: OfficialAPISubmissionAdapter | None = None,
        playwright_adapter: PlaywrightSubmissionAdapter | None = None,
        manual_adapter: ManualHandoffAdapter | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or load_settings()
        self._tracker = tracker or ApplicationTracker(settings=self._settings)
        self._official_api = official_api_adapter or OfficialAPISubmissionAdapter(
            timeout_seconds=float(self._settings.request_timeout_seconds)
        )
        self._playwright = playwright_adapter or PlaywrightSubmissionAdapter()
        self._manual = manual_adapter or ManualHandoffAdapter()

    def submit_application(
        self,
        *,
        workflow_state: WorkflowState | None,
        candidate: CandidateProfile | None,
        job: JobPosting | None,
        documents: GeneratedDocuments | None,
        approval_record: ApprovalRecord | None,
        confirmation: SubmissionConfirmation | None,
        channel: SubmissionChannel = SubmissionChannel.MANUAL_HANDOFF,
        match_score: float | None = None,
    ) -> SubmissionExecutionResult:
        """Validate preconditions, block duplicates/uncertain retries, execute channel, and track."""
        ok, err_cat, err_msg = validate_submission_preconditions(
            workflow_state=workflow_state,
            candidate=candidate,
            job=job,
            documents=documents,
            approval_record=approval_record,
            confirmation=confirmation,
            allowed_docs_dir=document_service.get_generated_docs_storage_dir(self._settings),
            channel=channel,
        )
        if not ok:
            logger.warning("Pre-submission check failed: category=%s.", err_cat)
            return SubmissionExecutionResult(
                status=SubmissionStatus.FAILED,
                error_category=err_cat,
                error_message=err_msg,
            )

        assert workflow_state is not None
        assert candidate is not None
        assert job is not None
        assert documents is not None
        assert approval_record is not None
        assert confirmation is not None

        self._tracker.upsert_candidate(candidate)
        self._tracker.upsert_workflow(workflow_state)
        app = self._tracker.create_or_get_application(
            candidate=candidate,
            job=job,
            workflow_id=workflow_state.workflow_id,
            documents=documents,
            approval_record=approval_record,
            match_score=match_score,
            submission_method=channel.value,
        )

        # Duplicate / uncertain submission guard
        blocked, blocking_attempt = self._tracker.has_blocking_prior_attempt(app.application_id)
        if blocked and blocking_attempt is not None:
            return SubmissionExecutionResult(
                status=SubmissionStatus.FAILED,
                application=app,
                attempt=blocking_attempt,
                error_category="duplicate_or_uncertain_attempt",
                error_message=(
                    f"Blocked duplicate submission: prior attempt '{blocking_attempt.attempt_id}' "
                    f"has status '{blocking_attempt.result_status.value}'. Reconcile first if UNKNOWN."
                ),
            )

        approved_files = [
            p
            for p in (documents.tailored_resume_path, documents.cover_letter_path)
            if p and Path(p).is_file()
        ]

        # Sample jobs must never be sent to external portals
        if job.is_sample and channel != SubmissionChannel.MANUAL_HANDOFF:
            outcome = AdapterOutcome(
                status=SubmissionStatus.MANUAL_HANDOFF,
                manual_handoff_url=job.job_url,
                error_category="sample_job_no_external_submission",
                error_message="Sample job fixtures cannot be submitted to external portals; routed to manual handoff.",
            )
        elif channel == SubmissionChannel.OFFICIAL_API:
            outcome = self._official_api.submit(
                candidate=candidate, job=job, documents=documents
            )
        elif channel == SubmissionChannel.PLAYWRIGHT:
            outcome = self._playwright.submit(
                candidate=candidate, job=job, documents=documents
            )
        else:
            outcome = self._manual.submit(job=job)

        now = datetime.now(timezone.utc)
        attempt = SubmissionAttemptRecord(
            application_id=app.application_id,
            workflow_id=workflow_state.workflow_id,
            job_id=job.job_id,
            document_id=documents.document_id,
            content_version=documents.content_version,
            approval_id=approval_record.approval_id,
            confirmation_id=confirmation.confirmation_id,
            submission_method=channel.value,
            result_status=outcome.status,
            error_category=outcome.error_category,
            error_message=outcome.error_message,
            provider_confirmation=outcome.provider_confirmation,
            attempted_at=now,
            updated_at=now,
        )
        self._tracker.record_submission_attempt(attempt)

        if outcome.status == SubmissionStatus.SUBMITTED:
            new_app_status = ApplicationStatus.SUBMITTED
            note = f"Submitted via {channel.value} (confirmation: {outcome.provider_confirmation})"
            sub_ts = now
        elif outcome.status == SubmissionStatus.MANUAL_HANDOFF:
            new_app_status = ApplicationStatus.MANUAL_SUBMISSION_REQUIRED
            note = outcome.error_message or "Manual application handoff prepared with approved documents."
            sub_ts = None
        elif outcome.status == SubmissionStatus.UNKNOWN:
            new_app_status = ApplicationStatus.ERROR
            note = f"Uncertain submission outcome (UNKNOWN): {outcome.error_message}"
            sub_ts = None
        else:
            new_app_status = ApplicationStatus.ERROR
            note = f"Submission failed [{outcome.error_category}]: {outcome.error_message}"
            sub_ts = None

        updated_app = self._tracker.update_application_status(
            app.application_id,
            new_app_status,
            changed_by="submitter",
            note=note,
            submission_timestamp=sub_ts,
            submission_method=channel.value,
            error_category=outcome.error_category,
            error_message=outcome.error_message,
        )

        return SubmissionExecutionResult(
            status=outcome.status,
            attempt=attempt,
            application=updated_app,
            provider_confirmation=outcome.provider_confirmation,
            manual_handoff_url=outcome.manual_handoff_url or job.job_url,
            approved_documents=approved_files,
            error_category=outcome.error_category,
            error_message=outcome.error_message,
        )
