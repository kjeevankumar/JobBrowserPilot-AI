"""Deterministic central workflow orchestrator coordinating JobPilot AI agents."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, ValidationError

from agents.application_submitter import (
    ApplicationSubmissionAgent,
    SubmissionChannel,
    SubmissionExecutionResult,
)
from agents.job_matcher import (
    JobMatchingAgent,
    MatchBatchResult,
    MatchFilter,
    load_match_results,
    save_match_results,
)
from agents.job_research import (
    JobResearchAgent,
    JobResearchResult,
    JobSearchQuery,
    load_discovered_jobs,
    save_discovered_jobs,
)
from agents.resume_analyzer import (
    ResumeAnalysisResult,
    ResumeAnalyzerAgent,
    load_confirmed_profile,
)
from config.settings import (
    Settings,
    atomic_write_text,
    ensure_contained_path,
    load_settings,
)
from schemas.application import (
    ApprovalRecord,
    ApprovalStatus,
    GeneratedDocuments,
    SubmissionStatus,
)
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
from schemas.workflow import WorkflowRunStatus, WorkflowStage, WorkflowState
from services.application_tracker import ApplicationTracker, SubmissionConfirmation
from services.approval_service import (
    ApprovalValidationError,
    invalidate_approvals_for_job,
    load_approval_record,
    record_approval_decision,
    require_valid_approval,
)
from services.document_service import sanitize_filename_part

logger = logging.getLogger("browserpilot.orchestrator")


class WorkflowError(Exception):
    """Base error raised by the workflow orchestrator."""


class InvalidTransitionError(WorkflowError):
    """Raised when an invalid WorkflowStage transition is attempted."""


class WorkflowGuardError(WorkflowError):
    """Raised when a safety or human-approval gate blocks a transition."""


class WorkflowPersistenceError(WorkflowError):
    """Raised when reading or writing persisted workflow state fails."""


VALID_TRANSITIONS: dict[WorkflowStage, set[WorkflowStage]] = {
    WorkflowStage.COLLECT_INPUT: {
        WorkflowStage.ANALYZE_RESUME,
        WorkflowStage.REVIEW_CANDIDATE,
        WorkflowStage.RESEARCH_JOBS,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.ANALYZE_RESUME: {
        WorkflowStage.REVIEW_CANDIDATE,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.REVIEW_CANDIDATE: {
        WorkflowStage.RESEARCH_JOBS,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.RESEARCH_JOBS: {
        WorkflowStage.MATCH_JOBS,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.MATCH_JOBS: {
        WorkflowStage.AWAIT_JOB_SELECTION,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.AWAIT_JOB_SELECTION: {
        WorkflowStage.GENERATE_DOCUMENTS,
        WorkflowStage.PENDING_HUMAN_APPROVAL,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.GENERATE_DOCUMENTS: {
        WorkflowStage.PENDING_HUMAN_APPROVAL,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.PENDING_HUMAN_APPROVAL: {
        WorkflowStage.APPROVED,
        WorkflowStage.READY_TO_SUBMIT,
        WorkflowStage.GENERATE_DOCUMENTS,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.APPROVED: {
        WorkflowStage.READY_TO_SUBMIT,
        WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.READY_TO_SUBMIT: {
        WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
        WorkflowStage.FAILED,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF: {
        WorkflowStage.TRACK_APPLICATION,
        WorkflowStage.COMPLETED,
        WorkflowStage.FAILED,
    },
    WorkflowStage.TRACK_APPLICATION: {
        WorkflowStage.COMPLETED,
        WorkflowStage.FAILED,
    },
    WorkflowStage.FAILED: {
        WorkflowStage.COLLECT_INPUT,
        WorkflowStage.ANALYZE_RESUME,
        WorkflowStage.REVIEW_CANDIDATE,
        WorkflowStage.RESEARCH_JOBS,
        WorkflowStage.MATCH_JOBS,
        WorkflowStage.CANCELLED,
    },
    WorkflowStage.COMPLETED: set(),
    WorkflowStage.CANCELLED: set(),
}

_STAGE_PROGRESS: dict[WorkflowStage, int] = {
    WorkflowStage.COLLECT_INPUT: 5,
    WorkflowStage.ANALYZE_RESUME: 15,
    WorkflowStage.REVIEW_CANDIDATE: 25,
    WorkflowStage.RESEARCH_JOBS: 45,
    WorkflowStage.MATCH_JOBS: 55,
    WorkflowStage.AWAIT_JOB_SELECTION: 60,
    WorkflowStage.GENERATE_DOCUMENTS: 70,
    WorkflowStage.PENDING_HUMAN_APPROVAL: 80,
    WorkflowStage.APPROVED: 85,
    WorkflowStage.READY_TO_SUBMIT: 90,
    WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF: 95,
    WorkflowStage.TRACK_APPLICATION: 98,
    WorkflowStage.COMPLETED: 100,
}


class WorkflowExecutionResult(BaseModel):
    """Structured result returned after running or resuming the workflow."""

    state: WorkflowState
    candidate: CandidateProfile | None = None
    research_result: JobResearchResult | None = None
    match_result: MatchBatchResult | None = None
    analysis_result: ResumeAnalysisResult | None = None


def get_workflow_storage_dir(settings: Settings | None = None) -> Path:
    active = settings or load_settings()
    wf_dir = active.project_root / "data" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    return wf_dir


def save_workflow_state(
    state: WorkflowState,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> Path:
    """Persist `WorkflowState` to local JSON storage."""
    try:
        target_dir = storage_dir or get_workflow_storage_dir(settings)
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_id = sanitize_filename_part(state.workflow_id, max_len=40)
        payload = state.model_dump_json(indent=2)
        wf_path = ensure_contained_path(target_dir, target_dir / f"{safe_id}.json")
        atomic_write_text(wf_path, payload)
        latest_path = ensure_contained_path(target_dir, target_dir / "latest_workflow.json")
        atomic_write_text(latest_path, payload)
        return wf_path
    except Exception as exc:
        raise WorkflowPersistenceError(f"Failed to save workflow state: {exc}") from exc


def load_workflow_state(
    workflow_id: str | None = None,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> WorkflowState | None:
    """Load a specific or latest `WorkflowState` from local JSON storage."""
    target_dir = storage_dir or get_workflow_storage_dir(settings)
    if workflow_id:
        safe_id = sanitize_filename_part(workflow_id, max_len=40)
        target_file = target_dir / f"{safe_id}.json"
    else:
        target_file = target_dir / "latest_workflow.json"
    try:
        ensure_contained_path(target_dir, target_file)
    except ValueError as exc:
        raise WorkflowPersistenceError(f"Invalid workflow path: {exc}") from exc
    if not target_file.is_file():
        return None
    try:
        return WorkflowState.model_validate_json(target_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, ValidationError) as exc:
        raise WorkflowPersistenceError(f"Failed to load workflow state: {exc}") from exc


def list_workflow_states(
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> list[WorkflowState]:
    """List persisted workflow states ordered newest-first."""
    target_dir = storage_dir or get_workflow_storage_dir(settings)
    states: list[WorkflowState] = []
    if not target_dir.is_dir():
        return states
    for file_path in target_dir.glob("*.json"):
        if file_path.name == "latest_workflow.json":
            continue
        try:
            states.append(WorkflowState.model_validate_json(file_path.read_text(encoding="utf-8")))
        except (OSError, ValidationError):
            logger.warning("Skipping invalid workflow file '%s'.", file_path.name)
    states.sort(key=lambda s: s.updated_at, reverse=True)
    return states


class WorkflowOrchestrator:
    """Deterministic workflow controller coordinating Resume, Research, and Matching agents."""

    def __init__(
        self,
        settings: Settings | None = None,
        resume_analyzer: ResumeAnalyzerAgent | None = None,
        job_researcher: JobResearchAgent | None = None,
        job_matcher: JobMatchingAgent | None = None,
        application_tracker: ApplicationTracker | None = None,
        application_submitter: ApplicationSubmissionAgent | None = None,
        workflow_storage_dir: Path | None = None,
    ) -> None:
        self._settings = settings or load_settings()
        self._resume_analyzer = resume_analyzer or ResumeAnalyzerAgent(settings=self._settings)
        self._job_researcher = job_researcher or JobResearchAgent(settings=self._settings)
        self._job_matcher = job_matcher or JobMatchingAgent()
        self._tracker = application_tracker
        self._submitter = application_submitter
        self._workflow_storage_dir = workflow_storage_dir

    def _save(self, state: WorkflowState) -> WorkflowState:
        save_workflow_state(state, storage_dir=self._workflow_storage_dir, settings=self._settings)
        return state

    def initialize_workflow(self, candidate: CandidateProfile | None = None) -> WorkflowState:
        """Create and persist a new WorkflowState at COLLECT_INPUT."""
        now = datetime.now(timezone.utc)
        state = WorkflowState(
            current_stage=WorkflowStage.COLLECT_INPUT,
            workflow_status=WorkflowRunStatus.IN_PROGRESS,
            candidate_id=candidate.candidate_id if candidate else None,
            target_role=candidate.target_role if candidate else None,
            preferred_location=candidate.preferred_location if candidate else None,
            progress_percent=_STAGE_PROGRESS[WorkflowStage.COLLECT_INPUT],
            progress_message="Workflow initialized",
            created_at=now,
            updated_at=now,
        )
        return self._save(state)

    def transition_stage(
        self,
        state: WorkflowState,
        target_stage: WorkflowStage,
        *,
        mark_current_completed: bool = True,
        workflow_status: WorkflowRunStatus | None = None,
        progress_message: str | None = None,
    ) -> WorkflowState:
        """Validate and execute a state transition, persisting intermediate state."""
        allowed = VALID_TRANSITIONS.get(state.current_stage, set())
        if target_stage not in allowed:
            raise InvalidTransitionError(
                f"Invalid workflow transition: {state.current_stage.value} -> {target_stage.value}"
            )

        # Human approval safety gate (PRD 5.9 / Phase 6 Requirement #6)
        if state.current_stage == WorkflowStage.PENDING_HUMAN_APPROVAL and target_stage in {
            WorkflowStage.APPROVED,
            WorkflowStage.READY_TO_SUBMIT,
        }:
            if not state.approval_granted:
                raise WorkflowGuardError(
                    "Cannot leave PENDING_HUMAN_APPROVAL without explicit human approval."
                )
            if not state.selected_job_id or not state.selected_document_version:
                raise WorkflowGuardError(
                    "Approval must be bound to a specific selected_job_id and selected_document_version."
                )

        if target_stage in {
            WorkflowStage.GENERATE_DOCUMENTS,
            WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
        }:
            raise NotImplementedError(
                f"Stage {target_stage.value} is not implemented in Phase 6 (scheduled for Phases 7–9)."
            )

        completed = list(state.completed_stages)
        if (
            mark_current_completed
            and state.current_stage not in {WorkflowStage.FAILED, WorkflowStage.CANCELLED}
            and state.current_stage not in completed
        ):
            completed.append(state.current_stage)

        next_status = workflow_status or state.workflow_status
        if target_stage == WorkflowStage.FAILED:
            next_status = WorkflowRunStatus.FAILED
        elif target_stage == WorkflowStage.CANCELLED:
            next_status = WorkflowRunStatus.CANCELLED
        elif target_stage == WorkflowStage.COMPLETED:
            next_status = WorkflowRunStatus.COMPLETED
        elif target_stage == WorkflowStage.AWAIT_JOB_SELECTION:
            next_status = WorkflowRunStatus.PAUSED_FOR_INPUT
        elif target_stage == WorkflowStage.PENDING_HUMAN_APPROVAL:
            next_status = WorkflowRunStatus.AWAITING_APPROVAL

        updated = state.model_copy(
            update={
                "current_stage": target_stage,
                "workflow_status": next_status,
                "completed_stages": completed,
                "progress_percent": _STAGE_PROGRESS.get(target_stage, state.progress_percent),
                "progress_message": progress_message or f"Entered stage {target_stage.value}",
                "updated_at": datetime.now(timezone.utc),
            }
        )
        logger.info(
            "Workflow %s transitioned: %s -> %s (status=%s).",
            updated.workflow_id,
            state.current_stage.value,
            target_stage.value,
            updated.workflow_status.value,
        )
        return self._save(updated)

    def fail_workflow(
        self,
        state: WorkflowState,
        *,
        failed_stage: WorkflowStage,
        error_category: str,
        error_message: str,
    ) -> WorkflowState:
        """Transition workflow to FAILED while recording the stage and category."""
        updated = state.model_copy(
            update={
                "current_stage": WorkflowStage.FAILED,
                "workflow_status": WorkflowRunStatus.FAILED,
                "failed_stage": failed_stage,
                "error_category": error_category,
                "error_message": error_message,
                "progress_message": f"Failed at {failed_stage.value}: {error_category}",
                "updated_at": datetime.now(timezone.utc),
            }
        )
        logger.warning(
            "Workflow %s failed at %s (category=%s).",
            updated.workflow_id,
            failed_stage.value,
            error_category,
        )
        return self._save(updated)

    def cancel_workflow(self, workflow_id_or_state: str | WorkflowState) -> WorkflowState:
        """Safely cancel a non-terminal workflow."""
        state = (
            load_workflow_state(
                workflow_id_or_state,
                storage_dir=self._workflow_storage_dir,
                settings=self._settings,
            )
            if isinstance(workflow_id_or_state, str)
            else workflow_id_or_state
        )
        if state is None:
            raise WorkflowPersistenceError("Workflow state not found for cancellation.")
        return self.transition_stage(
            state,
            WorkflowStage.CANCELLED,
            mark_current_completed=False,
            workflow_status=WorkflowRunStatus.CANCELLED,
            progress_message="Workflow cancelled by user",
        )

    def run_resume_analysis_step(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        mime_type: str | None = None,
        target_role: str | None = None,
        preferred_location: str | None = None,
    ) -> WorkflowExecutionResult:
        """Run COLLECT_INPUT -> ANALYZE_RESUME -> REVIEW_CANDIDATE and pause for user verification."""
        state = self.initialize_workflow()
        state = self.transition_stage(
            state,
            WorkflowStage.ANALYZE_RESUME,
            progress_message=f"Analyzing resume '{Path(filename).name}'",
        )
        analysis = self._resume_analyzer.analyze_resume_bytes(
            file_bytes=file_bytes,
            filename=filename,
            mime_type=mime_type,
            target_role=target_role,
            preferred_location=preferred_location,
        )
        if not analysis.success or analysis.profile is None:
            failed = self.fail_workflow(
                state,
                failed_stage=WorkflowStage.ANALYZE_RESUME,
                error_category=analysis.error_type or "resume_analysis_failed",
                error_message=analysis.error_message or "Resume analysis failed.",
            )
            return WorkflowExecutionResult(state=failed, analysis_result=analysis)

        state = state.model_copy(
            update={
                "candidate_id": analysis.profile.candidate_id,
                "target_role": analysis.profile.target_role,
                "preferred_location": analysis.profile.preferred_location,
                "source_warnings": list(analysis.warnings),
            }
        )
        state = self.transition_stage(
            state,
            WorkflowStage.REVIEW_CANDIDATE,
            workflow_status=WorkflowRunStatus.PAUSED_FOR_INPUT,
            progress_message="Resume analyzed — awaiting candidate verification",
        )
        return WorkflowExecutionResult(
            state=state,
            candidate=analysis.profile,
            analysis_result=analysis,
        )

    def run_from_confirmed_profile(
        self,
        candidate: CandidateProfile | None,
        query: JobSearchQuery,
        *,
        match_filter: MatchFilter | None = None,
        progress_callback: Callable[[WorkflowState], None] | None = None,
        existing_state: WorkflowState | None = None,
    ) -> WorkflowExecutionResult:
        """Execute workflow from candidate verification through job discovery and matching."""
        state = existing_state or self.initialize_workflow(candidate)
        if state.current_stage == WorkflowStage.COLLECT_INPUT:
            state = self.transition_stage(
                state,
                WorkflowStage.REVIEW_CANDIDATE,
                progress_message="Validating candidate profile",
            )
        if progress_callback:
            progress_callback(state)

        if candidate is None:
            failed = self.fail_workflow(
                state,
                failed_stage=WorkflowStage.REVIEW_CANDIDATE,
                error_category="missing_candidate_profile",
                error_message="No candidate profile available. Upload and confirm a resume first.",
            )
            return WorkflowExecutionResult(state=failed)

        if not candidate.is_verified:
            failed = self.fail_workflow(
                state,
                failed_stage=WorkflowStage.REVIEW_CANDIDATE,
                error_category="unverified_candidate_profile",
                error_message="Candidate profile has not been verified/confirmed yet.",
            )
            return WorkflowExecutionResult(state=failed, candidate=candidate)

        state = state.model_copy(
            update={
                "candidate_id": candidate.candidate_id,
                "target_role": candidate.target_role,
                "preferred_location": candidate.preferred_location,
                "error_category": None,
                "error_message": None,
                "failed_stage": None,
            }
        )

        # Stage: RESEARCH_JOBS (alias DISCOVER_JOBS)
        if state.current_stage == WorkflowStage.REVIEW_CANDIDATE:
            state = self.transition_stage(
                state,
                WorkflowStage.RESEARCH_JOBS,
                progress_message="Discovering jobs from permitted sources",
            )
            if progress_callback:
                progress_callback(state)

        research_result = self._execute_discovery_stage(state, candidate, query)
        if isinstance(research_result, WorkflowState):
            return WorkflowExecutionResult(state=research_result, candidate=candidate)

        state, research = research_result
        if progress_callback:
            progress_callback(state)

        # Stage: MATCH_JOBS
        state = self.transition_stage(
            state,
            WorkflowStage.MATCH_JOBS,
            progress_message="Computing deterministic job match scores",
        )
        if progress_callback:
            progress_callback(state)

        return self._execute_matching_stage(
            state=state,
            candidate=candidate,
            jobs=research.jobs,
            research=research,
            match_filter=match_filter,
            progress_callback=progress_callback,
        )

    def _execute_discovery_stage(
        self,
        state: WorkflowState,
        candidate: CandidateProfile,
        query: JobSearchQuery,
    ) -> tuple[WorkflowState, JobResearchResult] | WorkflowState:
        try:
            research = self._job_researcher.discover_jobs(query, candidate=candidate)
        except Exception as exc:
            return self.fail_workflow(
                state,
                failed_stage=WorkflowStage.RESEARCH_JOBS,
                error_category="job_sources_failed",
                error_message=f"Job discovery failed unexpectedly: {exc}",
            )

        statuses = research.source_statuses
        all_failed = bool(statuses) and not any(s.success for s in statuses)
        if all_failed:
            errors = "; ".join(s.error_message or s.source_label for s in statuses if not s.success)
            return self.fail_workflow(
                state,
                failed_stage=WorkflowStage.RESEARCH_JOBS,
                error_category="job_sources_failed",
                error_message=f"All job sources failed: {errors}",
            )

        if not research.jobs:
            return self.fail_workflow(
                state,
                failed_stage=WorkflowStage.RESEARCH_JOBS,
                error_category="no_jobs_found",
                error_message="Job discovery succeeded, but no matching jobs were found.",
            )

        try:
            save_discovered_jobs(research.jobs, settings=self._settings)
        except Exception as exc:
            return self.fail_workflow(
                state,
                failed_stage=WorkflowStage.RESEARCH_JOBS,
                error_category="persistence_failed",
                error_message=f"Failed to persist discovered jobs: {exc}",
            )

        partial_warnings = list(research.warnings)
        for status in statuses:
            if not status.success and status.error_message:
                partial_warnings.append(f"{status.source_label} failed: {status.error_message}")

        updated_state = self._save(
            state.model_copy(
                update={
                    "discovered_job_ids": [j.job_id for j in research.jobs],
                    "source_warnings": partial_warnings,
                    "summary": {
                        **state.summary,
                        "sources_queried": [s.source_label for s in statuses],
                        "sources_succeeded": sum(1 for s in statuses if s.success),
                        "sources_failed": sum(1 for s in statuses if not s.success),
                        "discovered_jobs_count": len(research.jobs),
                        "duplicates_removed": research.duplicates_removed,
                    },
                    "updated_at": datetime.now(timezone.utc),
                }
            )
        )
        return updated_state, research

    def _execute_matching_stage(
        self,
        *,
        state: WorkflowState,
        candidate: CandidateProfile,
        jobs: list[JobPosting],
        research: JobResearchResult | None,
        match_filter: MatchFilter | None,
        progress_callback: Callable[[WorkflowState], None] | None,
    ) -> WorkflowExecutionResult:
        try:
            batch = self._job_matcher.rank_and_filter(
                candidate=candidate,
                jobs=jobs,
                match_filter=match_filter,
            )
        except Exception as exc:
            failed = self.fail_workflow(
                state,
                failed_stage=WorkflowStage.MATCH_JOBS,
                error_category="matching_failed",
                error_message=f"Job matching failed: {exc}",
            )
            return WorkflowExecutionResult(
                state=failed,
                candidate=candidate,
                research_result=research,
            )

        try:
            matches_path = save_match_results(batch, settings=self._settings)
        except Exception as exc:
            failed = self.fail_workflow(
                state,
                failed_stage=WorkflowStage.MATCH_JOBS,
                error_category="persistence_failed",
                error_message=f"Failed to persist match results: {exc}",
            )
            return WorkflowExecutionResult(
                state=failed,
                candidate=candidate,
                research_result=research,
            )

        total_matches = len(batch.real_matches) + len(batch.sample_matches)
        updated = state.model_copy(
            update={
                "matching_results_path": str(matches_path),
                "matched_count": total_matches,
                "summary": {
                    **state.summary,
                    "real_matches_count": len(batch.real_matches),
                    "sample_matches_count": len(batch.sample_matches),
                    "top_real_score": (
                        batch.real_matches[0].match.score if batch.real_matches else None
                    ),
                },
            }
        )
        final_state = self.transition_stage(
            updated,
            WorkflowStage.AWAIT_JOB_SELECTION,
            workflow_status=WorkflowRunStatus.PAUSED_FOR_INPUT,
            progress_message=(
                f"Matched {len(batch.real_matches)} real and {len(batch.sample_matches)} sample jobs — "
                "awaiting job selection (Phase 7 document generation not yet active)"
            ),
        )
        if progress_callback:
            progress_callback(final_state)

        return WorkflowExecutionResult(
            state=final_state,
            candidate=candidate,
            research_result=research,
            match_result=batch,
        )

    def resume_workflow(
        self,
        workflow_id: str,
        *,
        candidate: CandidateProfile | None = None,
        query: JobSearchQuery | None = None,
        match_filter: MatchFilter | None = None,
        retry: bool = False,
    ) -> WorkflowExecutionResult:
        """Resume or retry a persisted workflow from its saved stage."""
        state = load_workflow_state(
            workflow_id,
            storage_dir=self._workflow_storage_dir,
            settings=self._settings,
        )
        if state is None:
            raise WorkflowPersistenceError(f"Workflow '{workflow_id}' was not found.")

        if state.current_stage in {WorkflowStage.COMPLETED, WorkflowStage.CANCELLED}:
            raise WorkflowGuardError(
                f"Cannot resume terminal workflow '{workflow_id}' in stage {state.current_stage.value}."
            )

        resolved_candidate = candidate or load_confirmed_profile(settings=self._settings)
        resolved_query = query or JobSearchQuery(
            greenhouse_tokens=list(self._settings.greenhouse_board_tokens)
        )

        if state.current_stage in {
            WorkflowStage.AWAIT_JOB_SELECTION,
            WorkflowStage.PENDING_HUMAN_APPROVAL,
            WorkflowStage.APPROVED,
            WorkflowStage.READY_TO_SUBMIT,
            WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
            WorkflowStage.TRACK_APPLICATION,
        }:
            return WorkflowExecutionResult(
                state=state,
                candidate=resolved_candidate,
                match_result=load_match_results(settings=self._settings),
            )

        if state.current_stage == WorkflowStage.FAILED:
            if not retry:
                raise WorkflowGuardError(
                    "Workflow is in FAILED state. Pass retry=True to retry from the failed stage."
                )
            resume_stage = state.failed_stage or WorkflowStage.REVIEW_CANDIDATE
            state = self.transition_stage(
                state,
                resume_stage,
                mark_current_completed=False,
                workflow_status=WorkflowRunStatus.IN_PROGRESS,
                progress_message=f"Retrying workflow from {resume_stage.value}",
            )
            state = self._save(
                state.model_copy(
                    update={
                        "retry_count": state.retry_count + 1,
                        "error_category": None,
                        "error_message": None,
                        "failed_stage": None,
                    }
                )
            )

        if state.current_stage == WorkflowStage.MATCH_JOBS:
            if resolved_candidate is None or not resolved_candidate.is_verified:
                failed = self.fail_workflow(
                    state,
                    failed_stage=WorkflowStage.MATCH_JOBS,
                    error_category="unverified_candidate_profile",
                    error_message="Confirmed candidate profile required to resume matching.",
                )
                return WorkflowExecutionResult(state=failed, candidate=resolved_candidate)
            persisted_jobs = load_discovered_jobs(settings=self._settings)
            if not persisted_jobs:
                failed = self.fail_workflow(
                    state,
                    failed_stage=WorkflowStage.MATCH_JOBS,
                    error_category="no_jobs_found",
                    error_message="No persisted jobs found to resume matching.",
                )
                return WorkflowExecutionResult(state=failed, candidate=resolved_candidate)
            return self._execute_matching_stage(
                state=state,
                candidate=resolved_candidate,
                jobs=persisted_jobs,
                research=None,
                match_filter=match_filter,
                progress_callback=None,
            )

        return self.run_from_confirmed_profile(
            candidate=resolved_candidate,
            query=resolved_query,
            match_filter=match_filter,
            existing_state=state,
        )

    def enter_approval_stage(
        self,
        state: WorkflowState,
        *,
        job: JobPosting,
        documents: GeneratedDocuments,
    ) -> WorkflowState:
        """Bind selected job and generated document version and enter PENDING_HUMAN_APPROVAL."""
        allowed_from = {
            WorkflowStage.AWAIT_JOB_SELECTION,
            WorkflowStage.GENERATE_DOCUMENTS,
            WorkflowStage.PENDING_HUMAN_APPROVAL,
            WorkflowStage.APPROVED,
        }
        if state.current_stage not in allowed_from:
            raise InvalidTransitionError(
                f"Cannot enter PENDING_HUMAN_APPROVAL from stage {state.current_stage.value}."
            )

        completed = list(state.completed_stages)
        for stage in (WorkflowStage.AWAIT_JOB_SELECTION, WorkflowStage.GENERATE_DOCUMENTS):
            if stage not in completed:
                completed.append(stage)

        updated = state.model_copy(
            update={
                "current_stage": WorkflowStage.PENDING_HUMAN_APPROVAL,
                "workflow_status": WorkflowRunStatus.AWAITING_APPROVAL,
                "completed_stages": completed,
                "selected_job_id": job.job_id,
                "selected_document_id": documents.document_id,
                "selected_document_version": documents.content_version,
                "approval_id": None,
                "approval_granted": False,
                "progress_percent": _STAGE_PROGRESS[WorkflowStage.PENDING_HUMAN_APPROVAL],
                "progress_message": f"Awaiting human review for {job.title} ({documents.content_version})",
                "updated_at": datetime.now(timezone.utc),
            }
        )
        return self._save(updated)

    def submit_approval_decision(
        self,
        state: WorkflowState,
        *,
        candidate: CandidateProfile,
        job: JobPosting,
        documents: GeneratedDocuments,
        decision: ApprovalStatus,
        reviewer_notes: str = "",
        approval_storage_dir: Path | None = None,
    ) -> tuple[WorkflowState, ApprovalRecord]:
        """Record an explicit human review decision and update WorkflowState safely."""
        if state.current_stage not in {
            WorkflowStage.PENDING_HUMAN_APPROVAL,
            WorkflowStage.APPROVED,
        }:
            raise InvalidTransitionError(
                f"Cannot record approval decision while workflow is in stage {state.current_stage.value}."
            )

        try:
            record = record_approval_decision(
                workflow_id=state.workflow_id,
                candidate=candidate,
                job=job,
                documents=documents,
                decision=decision,
                reviewer_notes=reviewer_notes,
                storage_dir=approval_storage_dir,
                settings=self._settings,
            )
        except ApprovalValidationError as exc:
            raise WorkflowGuardError(str(exc)) from exc

        if decision == ApprovalStatus.APPROVED:
            bound_state = state.model_copy(
                update={
                    "candidate_id": candidate.candidate_id,
                    "selected_job_id": job.job_id,
                    "selected_document_id": documents.document_id,
                    "selected_document_version": documents.content_version,
                    "approval_id": record.approval_id,
                    "approval_granted": True,
                }
            )
            if state.current_stage == WorkflowStage.PENDING_HUMAN_APPROVAL:
                next_state = self.transition_stage(
                    bound_state,
                    WorkflowStage.APPROVED,
                    workflow_status=WorkflowRunStatus.AWAITING_APPROVAL,
                    progress_message=f"Human approval recorded for version {documents.content_version}",
                )
            else:
                next_state = self._save(
                    bound_state.model_copy(update={"updated_at": datetime.now(timezone.utc)})
                )
            return next_state, record

        # REJECTED or NEEDS_EDITING must keep approval_granted=False and remain gated
        blocked_state = self._save(
            state.model_copy(
                update={
                    "current_stage": WorkflowStage.PENDING_HUMAN_APPROVAL,
                    "workflow_status": WorkflowRunStatus.PAUSED_FOR_INPUT,
                    "selected_job_id": job.job_id,
                    "selected_document_id": documents.document_id,
                    "selected_document_version": documents.content_version,
                    "approval_id": record.approval_id,
                    "approval_granted": False,
                    "progress_percent": _STAGE_PROGRESS[WorkflowStage.PENDING_HUMAN_APPROVAL],
                    "progress_message": f"Review decision: {decision.value} — submission blocked",
                    "updated_at": datetime.now(timezone.utc),
                }
            )
        )
        return blocked_state, record

    def advance_to_ready_to_submit(
        self,
        state: WorkflowState,
        *,
        candidate: CandidateProfile | None,
        job: JobPosting | None,
        documents: GeneratedDocuments | None,
        approval_record: ApprovalRecord | None = None,
        approval_storage_dir: Path | None = None,
    ) -> WorkflowState:
        """Backend-enforced gate before entering READY_TO_SUBMIT."""
        if state.current_stage not in {
            WorkflowStage.APPROVED,
            WorkflowStage.PENDING_HUMAN_APPROVAL,
        }:
            raise InvalidTransitionError(
                f"Cannot transition to READY_TO_SUBMIT from stage {state.current_stage.value}."
            )

        resolved_record = approval_record
        if resolved_record is None and state.approval_id:
            resolved_record = load_approval_record(
                approval_id=state.approval_id,
                storage_dir=approval_storage_dir,
                settings=self._settings,
            )
        if resolved_record is None and state.selected_job_id:
            resolved_record = load_approval_record(
                workflow_id=state.workflow_id,
                job_id=state.selected_job_id,
                storage_dir=approval_storage_dir,
                settings=self._settings,
            )

        try:
            require_valid_approval(
                workflow_state=state,
                candidate=candidate,
                job=job,
                documents=documents,
                approval_record=resolved_record,
            )
        except ApprovalValidationError as exc:
            raise WorkflowGuardError(f"Approval validation failed: {exc}") from exc

        return self.transition_stage(
            state,
            WorkflowStage.READY_TO_SUBMIT,
            workflow_status=WorkflowRunStatus.PAUSED_FOR_INPUT,
            progress_message="Human approval verified — ready for Phase 9 submission/handoff",
        )

    def invalidate_workflow_approval(
        self,
        state: WorkflowState,
        *,
        reason: str,
        new_documents: GeneratedDocuments | None = None,
        approval_storage_dir: Path | None = None,
    ) -> WorkflowState:
        """Invalidate any prior approval on the workflow when documents or context change."""
        if state.selected_job_id:
            invalidate_approvals_for_job(
                state.selected_job_id,
                reason,
                storage_dir=approval_storage_dir,
                settings=self._settings,
            )
        target_stage = (
            WorkflowStage.PENDING_HUMAN_APPROVAL
            if state.current_stage in {WorkflowStage.APPROVED, WorkflowStage.READY_TO_SUBMIT, WorkflowStage.PENDING_HUMAN_APPROVAL}
            else state.current_stage
        )
        updated = state.model_copy(
            update={
                "current_stage": target_stage,
                "workflow_status": (
                    WorkflowRunStatus.AWAITING_APPROVAL
                    if target_stage == WorkflowStage.PENDING_HUMAN_APPROVAL
                    else state.workflow_status
                ),
                "selected_document_id": (
                    new_documents.document_id if new_documents else state.selected_document_id
                ),
                "selected_document_version": (
                    new_documents.content_version
                    if new_documents
                    else state.selected_document_version
                ),
                "approval_id": None,
                "approval_granted": False,
                "progress_message": f"Approval invalidated: {reason}",
                "updated_at": datetime.now(timezone.utc),
            }
        )
        return self._save(updated)

    def execute_submission_step(
        self,
        state: WorkflowState,
        *,
        candidate: CandidateProfile | None,
        job: JobPosting | None,
        documents: GeneratedDocuments | None,
        approval_record: ApprovalRecord | None,
        confirmation: SubmissionConfirmation | None,
        channel: SubmissionChannel = SubmissionChannel.MANUAL_HANDOFF,
        match_score: float | None = None,
        approval_storage_dir: Path | None = None,
    ) -> tuple[WorkflowState, SubmissionExecutionResult]:
        """Revalidate approval + final confirmation, run ApplicationSubmissionAgent, and track."""
        if state.current_stage not in {
            WorkflowStage.APPROVED,
            WorkflowStage.READY_TO_SUBMIT,
        }:
            raise InvalidTransitionError(
                f"Cannot execute submission from stage {state.current_stage.value}; READY_TO_SUBMIT required."
            )

        resolved_record = approval_record
        if resolved_record is None and state.approval_id:
            resolved_record = load_approval_record(
                approval_id=state.approval_id,
                storage_dir=approval_storage_dir,
                settings=self._settings,
            )

        if state.current_stage == WorkflowStage.APPROVED:
            state = self.advance_to_ready_to_submit(
                state,
                candidate=candidate,
                job=job,
                documents=documents,
                approval_record=resolved_record,
                approval_storage_dir=approval_storage_dir,
            )

        tracker = self._tracker or ApplicationTracker(settings=self._settings)
        submitter = self._submitter or ApplicationSubmissionAgent(
            tracker=tracker,
            settings=self._settings,
        )

        # Enter SUBMISSION_OR_MANUAL_HANDOFF stage
        submitting_state = self._save(
            state.model_copy(
                update={
                    "current_stage": WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
                    "workflow_status": WorkflowRunStatus.IN_PROGRESS,
                    "completed_stages": (
                        state.completed_stages
                        if WorkflowStage.READY_TO_SUBMIT in state.completed_stages
                        else [*state.completed_stages, WorkflowStage.READY_TO_SUBMIT]
                    ),
                    "progress_percent": _STAGE_PROGRESS[WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF],
                    "progress_message": f"Executing {channel.value} submission step",
                    "updated_at": datetime.now(timezone.utc),
                }
            )
        )

        result = submitter.submit_application(
            workflow_state=state,
            candidate=candidate,
            job=job,
            documents=documents,
            approval_record=resolved_record,
            confirmation=confirmation,
            channel=channel,
            match_score=match_score,
        )

        app_id = result.application.application_id if result.application else state.application_id

        if result.status == SubmissionStatus.SUBMITTED:
            tracked_state = self.transition_stage(
                submitting_state.model_copy(update={"application_id": app_id}),
                WorkflowStage.TRACK_APPLICATION,
                progress_message="Submission confirmed — recorded in SQLite tracker",
            )
            final_state = self.transition_stage(
                tracked_state,
                WorkflowStage.COMPLETED,
                workflow_status=WorkflowRunStatus.COMPLETED,
                progress_message="Application submitted and tracked",
            )
            tracker.upsert_workflow(final_state)
            return final_state, result

        if result.status == SubmissionStatus.MANUAL_HANDOFF:
            tracked_state = self.transition_stage(
                submitting_state.model_copy(update={"application_id": app_id}),
                WorkflowStage.TRACK_APPLICATION,
                workflow_status=WorkflowRunStatus.PAUSED_FOR_INPUT,
                progress_message="Manual handoff prepared — complete submission on official URL",
            )
            tracker.upsert_workflow(tracked_state)
            return tracked_state, result

        if result.status == SubmissionStatus.UNKNOWN:
            uncertain_state = self._save(
                submitting_state.model_copy(
                    update={
                        "application_id": app_id,
                        "workflow_status": WorkflowRunStatus.PAUSED_FOR_INPUT,
                        "error_category": result.error_category or "submission_uncertain",
                        "error_message": result.error_message,
                        "progress_message": "Submission outcome UNKNOWN — reconciliation required before retry",
                        "updated_at": datetime.now(timezone.utc),
                    }
                )
            )
            tracker.upsert_workflow(uncertain_state)
            return uncertain_state, result

        failed_state = self.fail_workflow(
            submitting_state.model_copy(update={"application_id": app_id}),
            failed_stage=WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
            error_category=result.error_category or "submission_failed",
            error_message=result.error_message or "Application submission failed.",
        )
        tracker.upsert_workflow(failed_state)
        return failed_state, result
