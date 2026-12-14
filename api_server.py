"""Starlette + Uvicorn REST API bridging JobPilot AI backend with the Vite + React frontend."""

from __future__ import annotations

import atexit
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from agents.application_submitter import SubmissionChannel, create_final_confirmation
from agents.document_generator import DocumentGenerationAgent
from agents.job_matcher import (
    JobMatchingAgent,
    MatchBatchResult,
    MatchFilter,
    get_matches_storage_dir,
    load_match_results,
    save_match_results,
)
from agents.job_research import (
    DEFAULT_GREENHOUSE_PRESET_TOKENS,
    DEFAULT_LEVER_PRESET_TOKENS,
    JobResearchAgent,
    JobSearchQuery,
    load_discovered_jobs,
    save_discovered_jobs,
)
from agents.resume_analyzer import (
    ResumeAnalyzerAgent,
    apply_candidate_corrections,
    load_confirmed_profile,
    save_confirmed_profile,
)
from config.settings import Settings, configure_logging, ensure_contained_path, load_settings
from orchestrator.workflow import (
    WorkflowError,
    WorkflowOrchestrator,
    WorkflowPersistenceError,
    load_workflow_state,
    save_workflow_state,
)
from schemas.application import ApplicationStatus, ApprovalStatus, SubmissionStatus
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting, JobSource
from schemas.workflow import WorkflowStage, WorkflowState
from services import document_service
from services.application_tracker import ApplicationTracker
from services.approval_service import load_approval_record, validate_approval_for_submission
from services.cleanup_service import clear_runtime_workspace
from services.demo_service import (
    generate_demo_documents,
    get_demo_settings,
    initialize_demo_workspace,
    reset_demo_workspace,
)
from services.document_service import (
    DocumentDraftRecord,
    apply_document_edits,
    invalidate_if_stale,
    is_safe_generated_doc_path,
    load_document_draft_record,
    save_document_draft_record,
)
from services.gemini_service import create_gemini_service
from services.local_fallback import extract_profile_locally, generate_documents_locally

logger = logging.getLogger("browserpilot.api")

_APPROVAL_ENTRY_STAGES = {
    WorkflowStage.AWAIT_JOB_SELECTION,
    WorkflowStage.GENERATE_DOCUMENTS,
    WorkflowStage.PENDING_HUMAN_APPROVAL,
    WorkflowStage.APPROVED,
}


class _RuntimeSessionContext:
    """In-memory session holder layered over local JSON + SQLite storage."""

    def __init__(self, base_settings: Settings) -> None:
        self.base_settings = base_settings
        self.demo_mode: bool = False
        self.active_unverified_profile: CandidateProfile | None = None
        self.selected_job_id: str | None = None
        self.last_source_statuses: list[dict[str, Any]] = []
        self.last_search_warnings: list[str] = []

    @property
    def settings(self) -> Settings:
        return get_demo_settings(self.base_settings) if self.demo_mode else self.base_settings

    def get_candidate(self) -> CandidateProfile | None:
        if self.active_unverified_profile is not None:
            return self.active_unverified_profile
        return load_confirmed_profile(settings=self.settings)

    def reset_memory(self) -> None:
        self.demo_mode = False
        self.active_unverified_profile = None
        self.selected_job_id = None
        self.last_source_statuses = []
        self.last_search_warnings = []


def _get_ctx(request: Request) -> _RuntimeSessionContext:
    return request.app.state.ctx


def _get_tracker_safe(settings: Settings) -> tuple[ApplicationTracker | None, str | None]:
    try:
        return ApplicationTracker(settings=settings), None
    except Exception as exc:
        return None, str(exc)


def _load_workflow_safe(settings: Settings) -> WorkflowState | None:
    try:
        return load_workflow_state(settings=settings)
    except WorkflowPersistenceError:
        return None


def _ensure_docs_workflow(
    orchestrator: WorkflowOrchestrator,
    candidate: CandidateProfile,
    job: JobPosting,
    record: DocumentDraftRecord | None,
    settings: Settings,
    *,
    preparing_new_draft: bool = False,
) -> WorkflowState:
    state = _load_workflow_safe(settings)
    switching_job = (
        state is not None
        and state.selected_job_id is not None
        and state.selected_job_id != job.job_id
    )
    must_reset = (
        state is None
        or switching_job
        or state.current_stage in {WorkflowStage.COMPLETED, WorkflowStage.CANCELLED, WorkflowStage.FAILED}
        or (preparing_new_draft and state.current_stage not in _APPROVAL_ENTRY_STAGES)
        or state.current_stage
        in {
            WorkflowStage.COLLECT_INPUT,
            WorkflowStage.ANALYZE_RESUME,
            WorkflowStage.REVIEW_CANDIDATE,
            WorkflowStage.RESEARCH_JOBS,
            WorkflowStage.MATCH_JOBS,
        }
    )
    if must_reset:
        state = orchestrator.initialize_workflow(candidate)
        state = orchestrator.transition_stage(state, WorkflowStage.REVIEW_CANDIDATE)
        state = orchestrator.transition_stage(state, WorkflowStage.RESEARCH_JOBS)
        state = orchestrator.transition_stage(state, WorkflowStage.MATCH_JOBS)
        state = orchestrator.transition_stage(state, WorkflowStage.AWAIT_JOB_SELECTION)

    assert state is not None
    if record is not None and state.current_stage == WorkflowStage.AWAIT_JOB_SELECTION:
        state = orchestrator.enter_approval_stage(state, job=job, documents=record.documents)
    return state


def _clear_matches_file(settings: Settings) -> None:
    try:
        mdir = get_matches_storage_dir(settings)
        mfile = ensure_contained_path(mdir, mdir / "matches.json")
        if mfile.is_file():
            mfile.unlink(missing_ok=True)
    except Exception:
        pass


def _serialize_applications(tracker: ApplicationTracker | None) -> list[dict[str, Any]]:
    if tracker is None:
        return []
    apps = tracker.list_applications()
    result: list[dict[str, Any]] = []
    for app in apps:
        history = [h.model_dump(mode="json") for h in tracker.get_status_history(app.application_id)]
        attempts = [a.model_dump(mode="json") for a in tracker.get_submission_attempts(app.application_id)]
        data = app.model_dump(mode="json")
        data["history"] = history
        data["attempts"] = attempts
        result.append(data)
    return result


def _build_state_snapshot(ctx: _RuntimeSessionContext) -> dict[str, Any]:
    settings = ctx.settings
    candidate = ctx.get_candidate()
    jobs = load_discovered_jobs(settings=settings)
    matches = load_match_results(settings=settings)
    wf = _load_workflow_safe(settings)
    tracker, db_error = _get_tracker_safe(settings)
    apps = _serialize_applications(tracker)

    selected_job_id = ctx.selected_job_id or (wf.selected_job_id if wf else None)
    if not selected_job_id and jobs:
        selected_job_id = jobs[0].job_id

    return {
        "demo_mode": ctx.demo_mode,
        "gemini_configured": settings.is_gemini_configured(),
        "gemini_model": settings.gemini_model or "Not configured",
        "preset_greenhouse_tokens": list(settings.greenhouse_board_tokens or DEFAULT_GREENHOUSE_PRESET_TOKENS),
        "preset_lever_tokens": list(settings.lever_board_tokens or DEFAULT_LEVER_PRESET_TOKENS),
        "profile": candidate.model_dump(mode="json") if candidate else None,
        "jobs": [j.model_dump(mode="json") for j in jobs],
        "matches": matches.model_dump(mode="json") if matches else None,
        "workflow": wf.model_dump(mode="json") if wf else None,
        "selected_job_id": selected_job_id,
        "applications": apps,
        "db_error": db_error,
        "source_statuses": ctx.last_source_statuses,
        "search_warnings": ctx.last_search_warnings,
    }


async def api_health(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    return JSONResponse({"ok": True, "demo_mode": ctx.demo_mode})


async def api_get_state(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    return JSONResponse(_build_state_snapshot(ctx))


async def api_session_cleanup(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    clear_runtime_workspace(ctx.base_settings, include_demo=True, reinit_db=True)
    ctx.reset_memory()
    return JSONResponse({"cleaned": True, **_build_state_snapshot(ctx)})


async def api_resume_upload(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        return JSONResponse({"success": False, "error_message": "Please select a PDF or DOCX resume file."}, status_code=400)

    file_bytes = await upload.read()
    filename = getattr(upload, "filename", None) or "resume.pdf"
    mime_type = getattr(upload, "content_type", None)
    target_role = str(form.get("target_role") or "").strip() or None
    preferred_location = str(form.get("preferred_location") or "").strip() or None

    analyzer = ResumeAnalyzerAgent(settings=ctx.settings)
    result = analyzer.analyze_resume_bytes(
        file_bytes=file_bytes,
        filename=filename,
        mime_type=mime_type,
        target_role=target_role,
        preferred_location=preferred_location,
    )
    if (
        (not result.success or result.profile is None)
        and result.parse_result is not None
        and result.parse_result.success
        and result.error_type in {"service_unavailable", "quota_exceeded", "timeout"}
    ):
        fallback_profile = extract_profile_locally(
            resume_text=result.parse_result.text,
            filename=filename,
            target_role=target_role,
            preferred_location=preferred_location,
            reason=result.error_message or "Gemini AI is temporarily busy (503).",
        )
        ctx.active_unverified_profile = fallback_profile
        return JSONResponse(
            {
                "success": True,
                "fallback_used": True,
                "profile": fallback_profile.model_dump(mode="json"),
                "warnings": fallback_profile.extraction_warnings,
                "parse_metadata": result.parse_result.metadata.model_dump(mode="json"),
            }
        )

    if not result.success or result.profile is None:
        return JSONResponse(
            {
                "success": False,
                "error_type": result.error_type,
                "error_message": result.error_message or "Resume analysis failed.",
                "warnings": result.warnings,
            },
            status_code=400,
        )

    ctx.active_unverified_profile = result.profile
    return JSONResponse(
        {
            "success": True,
            "profile": result.profile.model_dump(mode="json"),
            "warnings": result.warnings,
            "parse_metadata": result.parse_result.metadata.model_dump(mode="json") if result.parse_result else None,
        }
    )


async def api_profile_confirm(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    base_profile = ctx.get_candidate()
    if base_profile is None:
        return JSONResponse({"success": False, "error_message": "Upload a resume first."}, status_code=400)

    try:
        confirmed = apply_candidate_corrections(base_profile, body, confirm=True)
        save_confirmed_profile(confirmed, settings=ctx.settings)
        ctx.active_unverified_profile = confirmed
        _clear_matches_file(ctx.settings)
        tracker, _ = _get_tracker_safe(ctx.settings)
        if tracker is not None:
            tracker.upsert_candidate(confirmed)
    except (ValueError, ValidationError) as exc:
        return JSONResponse({"success": False, "error_message": f"Invalid profile edits: {exc}"}, status_code=400)

    return JSONResponse({"success": True, "profile": confirmed.model_dump(mode="json"), "state": _build_state_snapshot(ctx)})


async def api_jobs_search(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    settings = ctx.settings
    candidate = ctx.get_candidate()

    raw_sources = body.get("sources") or ["lever", "greenhouse", "remotive", "jobicy", "himalayas", "arbeitnow"]
    sources: list[JobSource] = []
    for item in raw_sources:
        try:
            sources.append(JobSource(str(item).lower()))
        except ValueError:
            continue

    include_sample = bool(body.get("include_sample", False)) or JobSource.SAMPLE in sources
    gh_tokens = [str(t).strip() for t in (body.get("greenhouse_tokens") or []) if str(t).strip()]
    lv_tokens = [str(t).strip() for t in (body.get("lever_tokens") or []) if str(t).strip()]
    if JobSource.GREENHOUSE in sources and not gh_tokens:
        gh_tokens = list(settings.greenhouse_board_tokens or DEFAULT_GREENHOUSE_PRESET_TOKENS)
    if JobSource.LEVER in sources and not lv_tokens:
        lv_tokens = list(settings.lever_board_tokens or DEFAULT_LEVER_PRESET_TOKENS)

    query = JobSearchQuery(
        keywords=str(body.get("keywords") or ""),
        location=str(body.get("location") or ""),
        experience_level=str(body.get("experience_level") or ""),
        sources=[s for s in sources if s != JobSource.SAMPLE],
        greenhouse_tokens=gh_tokens,
        lever_tokens=lv_tokens,
        include_sample_fallback=include_sample,
        apply_candidate_defaults=False,
    )

    agent = JobResearchAgent(settings=settings)
    res = agent.discover_jobs(query, candidate=candidate)
    save_discovered_jobs(res.jobs, settings=settings)
    ctx.last_source_statuses = [s.model_dump(mode="json") for s in res.source_statuses]
    ctx.last_search_warnings = list(res.warnings)

    matches: MatchBatchResult | None = None
    if candidate is not None and res.jobs:
        matches = JobMatchingAgent().rank_and_filter(candidate, res.jobs)
        save_match_results(matches, settings=settings)
    else:
        _clear_matches_file(settings)

    return JSONResponse(
        {
            "success": True,
            "jobs": [j.model_dump(mode="json") for j in res.jobs],
            "matches": matches.model_dump(mode="json") if matches else None,
            "source_statuses": ctx.last_source_statuses,
            "warnings": ctx.last_search_warnings,
        }
    )


async def api_jobs_manual(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    settings = ctx.settings
    existing = load_discovered_jobs(settings=settings)
    agent = JobResearchAgent(settings=settings)
    manual_res, updated_jobs = agent.add_manual_job(
        title=str(body.get("title") or ""),
        description=str(body.get("description") or ""),
        company=str(body.get("company") or ""),
        location=str(body.get("location") or ""),
        job_url=str(body.get("job_url") or ""),
        fetch_from_url=bool(body.get("fetch_from_url", False)),
        existing_jobs=existing,
    )
    if not manual_res.success:
        return JSONResponse(
            {"success": False, "error_message": manual_res.error_message or "Could not add job."},
            status_code=400,
        )

    save_discovered_jobs(updated_jobs, settings=settings)
    candidate = ctx.get_candidate()
    matches: MatchBatchResult | None = None
    if candidate is not None and updated_jobs:
        matches = JobMatchingAgent().rank_and_filter(candidate, updated_jobs)
        save_match_results(matches, settings=settings)
    ctx.selected_job_id = manual_res.jobs[0].job_id
    return JSONResponse(
        {
            "success": True,
            "added_job": manual_res.jobs[0].model_dump(mode="json"),
            "jobs": [j.model_dump(mode="json") for j in updated_jobs],
            "matches": matches.model_dump(mode="json") if matches else None,
        }
    )


async def api_matches_compute(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    settings = ctx.settings
    candidate = ctx.get_candidate()
    jobs = load_discovered_jobs(settings=settings)
    if candidate is None:
        return JSONResponse({"success": False, "error_message": "Candidate profile required."}, status_code=400)
    if not jobs:
        return JSONResponse({"success": False, "error_message": "No discovered jobs to rank."}, status_code=400)

    flt = MatchFilter(
        min_score=float(body.get("min_score", 0.0)),
        role_query=str(body.get("role_query") or ""),
        location_query=str(body.get("location_query") or ""),
        experience_query=str(body.get("experience_query") or ""),
        include_sample=bool(body.get("include_sample", True)),
    )
    batch = JobMatchingAgent().rank_and_filter(candidate, jobs, match_filter=flt)
    save_match_results(batch, settings=settings)
    return JSONResponse({"success": True, "matches": batch.model_dump(mode="json")})


def _doc_bundle_payload(
    *,
    settings: Settings,
    candidate: CandidateProfile,
    job: JobPosting,
    record: DocumentDraftRecord | None,
    wf_state: WorkflowState | None,
) -> dict[str, Any]:
    if record is None:
        return {
            "job": job.model_dump(mode="json"),
            "record": None,
            "approval": None,
            "workflow": wf_state.model_dump(mode="json") if wf_state else None,
            "validation": {"is_valid": False, "reasons": ["Documents not generated yet."]},
        }

    checked_docs = invalidate_if_stale(record.documents, candidate, job, settings=settings)
    if checked_docs.is_stale and not record.documents.is_stale:
        record = record.model_copy(update={"documents": checked_docs})
        save_document_draft_record(record, settings=settings)

    approval = (
        load_approval_record(workflow_id=wf_state.workflow_id, job_id=job.job_id, settings=settings)
        if wf_state is not None
        else None
    )
    validation = validate_approval_for_submission(
        workflow_state=wf_state,
        candidate=candidate,
        job=job,
        documents=record.documents,
        approval_record=approval,
    )
    return {
        "job": job.model_dump(mode="json"),
        "record": record.model_dump(mode="json"),
        "approval": approval.model_dump(mode="json") if approval else None,
        "workflow": wf_state.model_dump(mode="json") if wf_state else None,
        "validation": {"is_valid": validation.is_valid, "reasons": validation.reasons},
    }


async def api_documents_get(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    settings = ctx.settings
    job_id = request.path_params["job_id"]
    ctx.selected_job_id = job_id
    candidate = ctx.get_candidate()
    jobs = load_discovered_jobs(settings=settings)
    job = next((j for j in jobs if j.job_id == job_id), None)
    if candidate is None or job is None:
        return JSONResponse({"success": False, "error_message": "Candidate or job not found."}, status_code=404)

    record = load_document_draft_record(job_id=job_id, settings=settings)
    wf = _load_workflow_safe(settings)
    if wf is not None and wf.selected_job_id != job_id:
        wf = wf.model_copy(update={"selected_job_id": job_id})
        save_workflow_state(wf, settings=settings)
    return JSONResponse(
        {
            "success": True,
            **_doc_bundle_payload(settings=settings, candidate=candidate, job=job, record=record, wf_state=wf),
        }
    )


async def api_documents_generate(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    settings = ctx.settings
    job_id = str(body.get("job_id") or "").strip()
    ctx.selected_job_id = job_id

    candidate = ctx.get_candidate()
    jobs = load_discovered_jobs(settings=settings)
    job = next((j for j in jobs if j.job_id == job_id), None)
    if candidate is None or not candidate.is_verified:
        return JSONResponse(
            {"success": False, "error_message": "Confirm your candidate profile before generating documents."},
            status_code=400,
        )
    if job is None:
        return JSONResponse({"success": False, "error_message": "Selected job was not found."}, status_code=404)

    use_demo_mock = bool(body.get("use_demo_mock", False)) or (ctx.demo_mode and not settings.is_gemini_configured())
    fallback_used = False
    if use_demo_mock:
        gen_res = generate_demo_documents(candidate, job, base_settings=ctx.base_settings)
    else:
        gen_res = DocumentGenerationAgent(settings=settings).generate_documents(candidate, job)
        if (
            (not gen_res.success or gen_res.record is None)
            and gen_res.error_type in {"service_unavailable", "quota_exceeded", "timeout"}
        ):
            gen_res = generate_documents_locally(
                candidate,
                job,
                reason=gen_res.error_message or "Gemini AI was temporarily busy (503).",
                settings=settings,
            )
            fallback_used = True

    if not gen_res.success or gen_res.record is None:
        return JSONResponse(
            {
                "success": False,
                "error_type": gen_res.error_type,
                "error_message": gen_res.error_message or "Document generation failed.",
                "fact_check_warnings": gen_res.fact_check_warnings,
            },
            status_code=400,
        )

    orchestrator = WorkflowOrchestrator(settings=settings)
    wf_state = _ensure_docs_workflow(
        orchestrator, candidate, job, gen_res.record, settings, preparing_new_draft=True
    )
    wf_state = orchestrator.enter_approval_stage(wf_state, job=job, documents=gen_res.record.documents)

    return JSONResponse(
        {
            "success": True,
            "fallback_used": fallback_used,
            **_doc_bundle_payload(
                settings=settings,
                candidate=candidate,
                job=job,
                record=gen_res.record,
                wf_state=wf_state,
            ),
        }
    )


async def api_documents_edit(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    settings = ctx.settings
    job_id = str(body.get("job_id") or "").strip()

    candidate = ctx.get_candidate()
    jobs = load_discovered_jobs(settings=settings)
    job = next((j for j in jobs if j.job_id == job_id), None)
    record = load_document_draft_record(job_id=job_id, settings=settings)
    if candidate is None or job is None or record is None:
        return JSONResponse({"success": False, "error_message": "Document draft not found."}, status_code=404)

    updated_record = apply_document_edits(
        record,
        candidate,
        job,
        new_resume_summary=body.get("resume_summary"),
        new_cover_letter_text=body.get("cover_letter_text"),
        settings=settings,
    )
    orchestrator = WorkflowOrchestrator(settings=settings)
    wf_state = _ensure_docs_workflow(orchestrator, candidate, job, updated_record, settings)
    wf_state = orchestrator.invalidate_workflow_approval(
        wf_state,
        reason="Documents edited; fresh approval required.",
        new_documents=updated_record.documents,
    )
    return JSONResponse(
        {
            "success": True,
            **_doc_bundle_payload(
                settings=settings,
                candidate=candidate,
                job=job,
                record=updated_record,
                wf_state=wf_state,
            ),
        }
    )


async def api_documents_approve(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    settings = ctx.settings
    job_id = str(body.get("job_id") or "").strip()
    decision_raw = str(body.get("decision") or "APPROVED").upper()
    reviewer_notes = str(body.get("reviewer_notes") or "")

    try:
        decision = ApprovalStatus(decision_raw)
    except ValueError:
        return JSONResponse({"success": False, "error_message": f"Invalid decision '{decision_raw}'."}, status_code=400)

    candidate = ctx.get_candidate()
    jobs = load_discovered_jobs(settings=settings)
    job = next((j for j in jobs if j.job_id == job_id), None)
    record = load_document_draft_record(job_id=job_id, settings=settings)
    if candidate is None or job is None or record is None:
        return JSONResponse({"success": False, "error_message": "Document draft not found."}, status_code=404)

    tracker, _ = _get_tracker_safe(settings)
    orchestrator = WorkflowOrchestrator(settings=settings, application_tracker=tracker)

    try:
        wf_state = _ensure_docs_workflow(orchestrator, candidate, job, record, settings)
        if wf_state.current_stage not in {WorkflowStage.PENDING_HUMAN_APPROVAL, WorkflowStage.APPROVED}:
            wf_state = _ensure_docs_workflow(
                orchestrator, candidate, job, record, settings, preparing_new_draft=True
            )
        wf_state = orchestrator.enter_approval_stage(wf_state, job=job, documents=record.documents)
        wf_state, approval_rec = orchestrator.submit_approval_decision(
            wf_state,
            candidate=candidate,
            job=job,
            documents=record.documents,
            decision=decision,
            reviewer_notes=reviewer_notes,
        )
        if decision == ApprovalStatus.APPROVED:
            wf_state = orchestrator.advance_to_ready_to_submit(
                wf_state,
                candidate=candidate,
                job=job,
                documents=record.documents,
                approval_record=approval_rec,
            )
        updated_docs = record.documents.model_copy(update={"approval_status": decision})
        record = record.model_copy(update={"documents": updated_docs})
        save_document_draft_record(record, settings=settings)
        if tracker is not None:
            tracker.upsert_candidate(candidate)
            tracker.upsert_workflow(wf_state)
            tracker.upsert_generated_documents(record.documents, candidate_id=candidate.candidate_id)
            tracker.upsert_approval_record(approval_rec)
    except WorkflowError as exc:
        return JSONResponse({"success": False, "error_message": f"Approval blocked: {exc}"}, status_code=400)

    return JSONResponse(
        {
            "success": True,
            **_doc_bundle_payload(
                settings=settings,
                candidate=candidate,
                job=job,
                record=record,
                wf_state=wf_state,
            ),
        }
    )


async def api_documents_download(request: Request) -> Response:
    ctx = _get_ctx(request)
    settings = ctx.settings
    job_id = request.query_params.get("job_id", "").strip()
    doc_type = request.query_params.get("doc_type", "resume").strip()
    record = load_document_draft_record(job_id=job_id, settings=settings)
    if record is None:
        return JSONResponse({"error": "Document record not found."}, status_code=404)

    target_path_str = (
        record.documents.cover_letter_path
        if doc_type == "cover_letter"
        else record.documents.tailored_resume_path
    )
    allowed_dir = document_service.get_generated_docs_storage_dir(settings)
    if not is_safe_generated_doc_path(target_path_str, allowed_dir=allowed_dir):
        return JSONResponse({"error": "Document file not available or failed path verification."}, status_code=404)

    file_path = Path(target_path_str or "")
    return FileResponse(
        path=str(file_path),
        filename=file_path.name,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


async def api_applications_list(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    tracker, db_error = _get_tracker_safe(ctx.settings)
    return JSONResponse({"applications": _serialize_applications(tracker), "db_error": db_error})


async def api_applications_submit(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    settings = ctx.settings
    job_id = str(body.get("job_id") or "").strip()
    confirmed = bool(body.get("confirmed", False))
    channel_raw = str(body.get("channel") or SubmissionChannel.MANUAL_HANDOFF.value)

    if not confirmed:
        return JSONResponse(
            {"success": False, "error_message": "Please check the Final Confirmation box before submitting."},
            status_code=400,
        )
    try:
        channel = SubmissionChannel(channel_raw)
    except ValueError:
        channel = SubmissionChannel.MANUAL_HANDOFF

    candidate = ctx.get_candidate()
    jobs = load_discovered_jobs(settings=settings)
    job = next((j for j in jobs if j.job_id == job_id), None)
    wf_state = _load_workflow_safe(settings)
    record = load_document_draft_record(job_id=job_id, settings=settings)
    if candidate is None or job is None or wf_state is None or record is None:
        return JSONResponse({"success": False, "error_message": "Approved workflow context not found."}, status_code=400)

    approval_rec = load_approval_record(workflow_id=wf_state.workflow_id, job_id=job_id, settings=settings)
    if approval_rec is None:
        return JSONResponse({"success": False, "error_message": "Approval record not found."}, status_code=400)

    tracker, db_error = _get_tracker_safe(settings)
    if tracker is None:
        return JSONResponse({"success": False, "error_message": db_error or "Database unavailable."}, status_code=500)

    confirmation = create_final_confirmation(
        candidate=candidate,
        job=job,
        documents=record.documents,
        approval_record=approval_rec,
        submission_method=channel.value,
    )
    orchestrator = WorkflowOrchestrator(settings=settings, application_tracker=tracker)
    try:
        new_state, exec_res = orchestrator.execute_submission_step(
            wf_state,
            candidate=candidate,
            job=job,
            documents=record.documents,
            approval_record=approval_rec,
            confirmation=confirmation,
            channel=channel,
        )
    except WorkflowError as exc:
        return JSONResponse({"success": False, "error_message": f"Submission blocked: {exc}"}, status_code=400)

    return JSONResponse(
        {
            "success": exec_res.status in {SubmissionStatus.SUBMITTED, SubmissionStatus.MANUAL_HANDOFF},
            "submission": exec_res.model_dump(mode="json"),
            "workflow": new_state.model_dump(mode="json"),
            "applications": _serialize_applications(tracker),
        }
    )


async def api_application_status_update(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    body = await request.json()
    app_id = request.path_params["application_id"]
    new_status_raw = str(body.get("status") or "").strip()
    note = str(body.get("note") or "").strip()

    try:
        new_status = ApplicationStatus(new_status_raw)
    except ValueError:
        return JSONResponse({"success": False, "error_message": f"Invalid status '{new_status_raw}'."}, status_code=400)

    tracker, db_error = _get_tracker_safe(ctx.settings)
    if tracker is None:
        return JSONResponse({"success": False, "error_message": db_error or "Database unavailable."}, status_code=500)

    tracker.update_application_status(app_id, new_status, changed_by="candidate", note=note)
    return JSONResponse({"success": True, "applications": _serialize_applications(tracker)})


async def api_demo_load(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    initialize_demo_workspace(ctx.base_settings)
    ctx.demo_mode = True
    ctx.active_unverified_profile = None
    ctx.selected_job_id = None
    return JSONResponse({"success": True, "state": _build_state_snapshot(ctx)})


async def api_demo_reset(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    reset_demo_workspace(ctx.base_settings)
    initialize_demo_workspace(ctx.base_settings)
    ctx.demo_mode = True
    ctx.active_unverified_profile = None
    ctx.selected_job_id = None
    return JSONResponse({"success": True, "state": _build_state_snapshot(ctx)})


async def api_demo_exit(request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    ctx.demo_mode = False
    ctx.active_unverified_profile = None
    ctx.selected_job_id = None
    return JSONResponse({"success": True, "state": _build_state_snapshot(ctx)})


def create_app(
    settings: Settings | None = None,
    *,
    clean_on_startup: bool = True,
) -> Starlette:
    """Create the JobPilot AI ASGI application."""
    base_settings = settings or load_settings()
    configure_logging(base_settings)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        if clean_on_startup and not os.environ.get("PYTEST_CURRENT_TEST"):
            clear_runtime_workspace(base_settings, include_demo=True, reinit_db=True)
            atexit.register(clear_runtime_workspace, base_settings, include_demo=True, reinit_db=False)
        yield
        if clean_on_startup and not os.environ.get("PYTEST_CURRENT_TEST"):
            clear_runtime_workspace(base_settings, include_demo=True, reinit_db=False)

    routes: list[Any] = [
        Route("/api/health", api_health, methods=["GET"]),
        Route("/api/state", api_get_state, methods=["GET"]),
        Route("/api/session/cleanup", api_session_cleanup, methods=["POST"]),
        Route("/api/session/reset", api_session_cleanup, methods=["POST"]),
        Route("/api/resume/upload", api_resume_upload, methods=["POST"]),
        Route("/api/profile/confirm", api_profile_confirm, methods=["POST"]),
        Route("/api/jobs/search", api_jobs_search, methods=["POST"]),
        Route("/api/jobs/manual", api_jobs_manual, methods=["POST"]),
        Route("/api/matches/compute", api_matches_compute, methods=["POST"]),
        Route("/api/documents/download", api_documents_download, methods=["GET"]),
        Route("/api/documents/generate", api_documents_generate, methods=["POST"]),
        Route("/api/documents/edit", api_documents_edit, methods=["POST"]),
        Route("/api/documents/approve", api_documents_approve, methods=["POST"]),
        Route("/api/documents/{job_id:path}", api_documents_get, methods=["GET"]),
        Route("/api/applications", api_applications_list, methods=["GET"]),
        Route("/api/applications/submit", api_applications_submit, methods=["POST"]),
        Route("/api/applications/{application_id}/status", api_application_status_update, methods=["POST"]),
        Route("/api/demo/load", api_demo_load, methods=["POST"]),
        Route("/api/demo/reset", api_demo_reset, methods=["POST"]),
        Route("/api/demo/exit", api_demo_exit, methods=["POST"]),
    ]

    dist_dir = base_settings.project_root / "frontend-react" / "dist"
    if dist_dir.is_dir():
        routes.append(Mount("/", app=StaticFiles(directory=str(dist_dir), html=True), name="spa"))

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.ctx = _RuntimeSessionContext(base_settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:8000", "http://127.0.0.1:8000"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api_server:app", host="127.0.0.1", port=8000, reload=False)
