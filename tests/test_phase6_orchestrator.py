"""Phase 6 tests for WorkflowOrchestrator, state transitions, persistence, retry, guards, and Dashboard UI."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from agents.job_matcher import JobMatchingAgent
from agents.job_research import JobResearchAgent, JobSearchQuery
from config.settings import Settings, configure_logging
from orchestrator.workflow import (
    InvalidTransitionError,
    WorkflowGuardError,
    WorkflowOrchestrator,
    WorkflowPersistenceError,
    load_workflow_state,
    save_workflow_state,
)
from schemas.candidate import CandidateProfile
from schemas.job import JobSource
from schemas.workflow import WorkflowRunStatus, WorkflowStage, WorkflowState
from services.job_sources import ArbeitnowJobSource, GreenhouseJobSource


def _test_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=tmp_path,
        gemini_api_key="",
        gemini_model="",
        greenhouse_board_tokens=[],
        arbeitnow_enabled=True,
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _verified_candidate() -> CandidateProfile:
    return CandidateProfile(
        candidate_id="cand-wf-1",
        full_name="Alex Rivera",
        target_role="Backend Python Engineer",
        preferred_location="Remote",
        experience_years=3.0,
        technical_skills=["Python", "FastAPI", "PostgreSQL"],
        source_resume_filename="alex.pdf",
        is_verified=True,
    )


def _arbeitnow_ok_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": [
                {
                    "slug": "backend-py-1",
                    "company_name": "CloudCo",
                    "title": "Backend Python Engineer",
                    "description": "<p>Build services in Python, FastAPI, and PostgreSQL. 2+ years experience.</p>",
                    "remote": True,
                    "url": "https://www.arbeitnow.com/jobs/backend-py-1",
                    "tags": ["Python", "FastAPI"],
                    "location": "Remote",
                }
            ],
            "links": {"next": None},
        },
    )


def test_successful_workflow_through_job_matching(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    researcher = JobResearchAgent(
        settings=settings,
        arbeitnow_source=ArbeitnowJobSource(client=_mock_client(_arbeitnow_ok_handler)),
    )
    orchestrator = WorkflowOrchestrator(settings=settings, job_researcher=researcher)
    cand = _verified_candidate()

    result = orchestrator.run_from_confirmed_profile(
        cand,
        JobSearchQuery(sources=[JobSource.ARBEITNOW]),
    )

    state = result.state
    assert state.current_stage == WorkflowStage.AWAIT_JOB_SELECTION
    assert state.workflow_status == WorkflowRunStatus.PAUSED_FOR_INPUT
    assert state.completed_stages == [
        WorkflowStage.COLLECT_INPUT,
        WorkflowStage.REVIEW_CANDIDATE,
        WorkflowStage.RESEARCH_JOBS,
        WorkflowStage.MATCH_JOBS,
    ]
    # Future phases must NEVER be marked completed in Phase 6
    assert WorkflowStage.GENERATE_DOCUMENTS not in state.completed_stages
    assert WorkflowStage.PENDING_HUMAN_APPROVAL not in state.completed_stages
    assert WorkflowStage.COMPLETED not in state.completed_stages

    assert state.discovered_job_ids == ["arbeitnow:backend-py-1"]
    assert state.matched_count == 1
    assert state.matching_results_path is not None
    assert Path(state.matching_results_path).is_file()
    assert result.match_result is not None
    assert len(result.match_result.real_matches) == 1


def test_missing_and_unverified_candidate_profiles_fail_safely(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    orchestrator = WorkflowOrchestrator(settings=settings)
    query = JobSearchQuery(sources=[JobSource.SAMPLE], include_sample_fallback=True)

    missing_res = orchestrator.run_from_confirmed_profile(None, query)
    assert missing_res.state.current_stage == WorkflowStage.FAILED
    assert missing_res.state.failed_stage == WorkflowStage.REVIEW_CANDIDATE
    assert missing_res.state.error_category == "missing_candidate_profile"

    unverified = _verified_candidate().model_copy(update={"is_verified": False})
    unverified_res = orchestrator.run_from_confirmed_profile(unverified, query)
    assert unverified_res.state.current_stage == WorkflowStage.FAILED
    assert unverified_res.state.failed_stage == WorkflowStage.REVIEW_CANDIDATE
    assert unverified_res.state.error_category == "unverified_candidate_profile"


def test_resume_analysis_step_failure_isolated(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    orchestrator = WorkflowOrchestrator(settings=settings)
    res = orchestrator.run_resume_analysis_step(
        file_bytes=b"corrupt-pdf-bytes",
        filename="bad.pdf",
    )
    assert res.state.current_stage == WorkflowStage.FAILED
    assert res.state.failed_stage == WorkflowStage.ANALYZE_RESUME
    assert res.state.error_category == "parse_corrupted_file"


def test_invalid_transitions_rejected(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    orchestrator = WorkflowOrchestrator(settings=settings)
    state = orchestrator.initialize_workflow()

    with pytest.raises(InvalidTransitionError):
        orchestrator.transition_stage(state, WorkflowStage.COMPLETED)

    terminal = state.model_copy(update={"current_stage": WorkflowStage.COMPLETED})
    with pytest.raises(InvalidTransitionError):
        orchestrator.transition_stage(terminal, WorkflowStage.RESEARCH_JOBS)


def test_partial_provider_failure_continues_workflow(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)

    def gh_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    researcher = JobResearchAgent(
        settings=settings,
        greenhouse_source=GreenhouseJobSource(client=_mock_client(gh_fail)),
        arbeitnow_source=ArbeitnowJobSource(client=_mock_client(_arbeitnow_ok_handler)),
    )
    orchestrator = WorkflowOrchestrator(settings=settings, job_researcher=researcher)
    res = orchestrator.run_from_confirmed_profile(
        _verified_candidate(),
        JobSearchQuery(
            sources=[JobSource.GREENHOUSE, JobSource.ARBEITNOW],
            greenhouse_tokens=["failing-co"],
        ),
    )

    assert res.state.current_stage == WorkflowStage.AWAIT_JOB_SELECTION
    assert res.state.matched_count == 1
    assert any("Greenhouse" in w for w in res.state.source_warnings)


def test_all_providers_failing_and_no_jobs_found(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)

    def fail_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "down"})

    def empty_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [], "links": {"next": None}})

    orch_fail = WorkflowOrchestrator(
        settings=settings,
        job_researcher=JobResearchAgent(
            settings=settings,
            arbeitnow_source=ArbeitnowJobSource(client=_mock_client(fail_500)),
        ),
    )
    res_fail = orch_fail.run_from_confirmed_profile(
        _verified_candidate(),
        JobSearchQuery(sources=[JobSource.ARBEITNOW]),
    )
    assert res_fail.state.current_stage == WorkflowStage.FAILED
    assert res_fail.state.failed_stage == WorkflowStage.RESEARCH_JOBS
    assert res_fail.state.error_category == "job_sources_failed"

    orch_empty = WorkflowOrchestrator(
        settings=settings,
        job_researcher=JobResearchAgent(
            settings=settings,
            arbeitnow_source=ArbeitnowJobSource(client=_mock_client(empty_ok)),
        ),
    )
    res_empty = orch_empty.run_from_confirmed_profile(
        _verified_candidate(),
        JobSearchQuery(sources=[JobSource.ARBEITNOW]),
    )
    assert res_empty.state.current_stage == WorkflowStage.FAILED
    assert res_empty.state.failed_stage == WorkflowStage.RESEARCH_JOBS
    assert res_empty.state.error_category == "no_jobs_found"


def test_matching_failure_handled_and_recorded(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)

    class _BrokenMatcher(JobMatchingAgent):
        def rank_and_filter(self, candidate, jobs, match_filter=None):
            raise RuntimeError("Simulated matcher failure")

    researcher = JobResearchAgent(
        settings=settings,
        arbeitnow_source=ArbeitnowJobSource(client=_mock_client(_arbeitnow_ok_handler)),
    )
    orchestrator = WorkflowOrchestrator(
        settings=settings,
        job_researcher=researcher,
        job_matcher=_BrokenMatcher(),
    )
    res = orchestrator.run_from_confirmed_profile(
        _verified_candidate(),
        JobSearchQuery(sources=[JobSource.ARBEITNOW]),
    )
    assert res.state.current_stage == WorkflowStage.FAILED
    assert res.state.failed_stage == WorkflowStage.MATCH_JOBS
    assert res.state.error_category == "matching_failed"


def test_workflow_persistence_retry_resume_and_cancellation(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    cand = _verified_candidate()

    def fail_once_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "temporary"})

    # 1. Fail during discovery and verify state is persisted
    orch_fail = WorkflowOrchestrator(
        settings=settings,
        job_researcher=JobResearchAgent(
            settings=settings,
            arbeitnow_source=ArbeitnowJobSource(client=_mock_client(fail_once_500)),
        ),
    )
    failed_res = orch_fail.run_from_confirmed_profile(
        cand,
        JobSearchQuery(sources=[JobSource.ARBEITNOW]),
    )
    wf_id = failed_res.state.workflow_id
    assert failed_res.state.current_stage == WorkflowStage.FAILED

    reloaded = load_workflow_state(wf_id, settings=settings)
    assert reloaded is not None
    assert reloaded.failed_stage == WorkflowStage.RESEARCH_JOBS

    # 2. Resume without retry=True must be blocked
    with pytest.raises(WorkflowGuardError):
        orch_fail.resume_workflow(wf_id, candidate=cand, retry=False)

    # 3. Retry with recovered provider succeeds and increments retry_count
    orch_ok = WorkflowOrchestrator(
        settings=settings,
        job_researcher=JobResearchAgent(
            settings=settings,
            arbeitnow_source=ArbeitnowJobSource(client=_mock_client(_arbeitnow_ok_handler)),
        ),
    )
    resumed = orch_ok.resume_workflow(
        wf_id,
        candidate=cand,
        query=JobSearchQuery(sources=[JobSource.ARBEITNOW]),
        retry=True,
    )
    assert resumed.state.current_stage == WorkflowStage.AWAIT_JOB_SELECTION
    assert resumed.state.retry_count == 1
    assert resumed.state.matched_count == 1

    # 4. Cancellation works cleanly from AWAIT_JOB_SELECTION
    cancelled = orch_ok.cancel_workflow(wf_id)
    assert cancelled.current_stage == WorkflowStage.CANCELLED
    assert cancelled.workflow_status == WorkflowRunStatus.CANCELLED

    # Resuming a cancelled workflow is blocked
    with pytest.raises(WorkflowGuardError):
        orch_ok.resume_workflow(wf_id, candidate=cand)


def test_persistence_failure_raises_controlled_error(tmp_path: Path) -> None:
    blocked_path = tmp_path / "not_a_directory"
    blocked_path.write_text("file-blocking-dir", encoding="utf-8")
    with pytest.raises(WorkflowPersistenceError):
        save_workflow_state(WorkflowState(), storage_dir=blocked_path)


def test_human_approval_gate_and_future_stage_boundaries(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    orchestrator = WorkflowOrchestrator(settings=settings)

    # Cannot advance to Phase 7 document generation or Phase 9 submission in Phase 6
    awaiting_sel = WorkflowState(current_stage=WorkflowStage.AWAIT_JOB_SELECTION)
    with pytest.raises(NotImplementedError):
        orchestrator.transition_stage(awaiting_sel, WorkflowStage.GENERATE_DOCUMENTS)

    ready_state = WorkflowState(current_stage=WorkflowStage.READY_TO_SUBMIT)
    with pytest.raises(NotImplementedError):
        orchestrator.transition_stage(ready_state, WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF)

    # Cannot leave PENDING_HUMAN_APPROVAL without explicit approval_granted + job + doc version
    pending = WorkflowState(
        current_stage=WorkflowStage.PENDING_HUMAN_APPROVAL,
        selected_job_id="job-1",
        selected_document_version="v1",
        approval_granted=False,
    )
    with pytest.raises(WorkflowGuardError):
        orchestrator.transition_stage(pending, WorkflowStage.READY_TO_SUBMIT)

    missing_version = WorkflowState(
        current_stage=WorkflowStage.PENDING_HUMAN_APPROVAL,
        selected_job_id="job-1",
        selected_document_version=None,
        approval_granted=True,
    )
    with pytest.raises(WorkflowGuardError):
        orchestrator.transition_stage(missing_version, WorkflowStage.APPROVED)

    approved_ready = WorkflowState(
        current_stage=WorkflowStage.PENDING_HUMAN_APPROVAL,
        selected_job_id="job-1",
        selected_document_version="v1-sha256",
        approval_granted=True,
    )
    next_state = orchestrator.transition_stage(approved_ready, WorkflowStage.READY_TO_SUBMIT)
    assert next_state.current_stage == WorkflowStage.READY_TO_SUBMIT


def test_workflow_logs_contain_no_pii_or_secrets(tmp_path: Path) -> None:
    secret = "AIzaSyWorkflowSecretKey1234567890"
    settings = _test_settings(tmp_path).model_copy(update={}) if hasattr(Settings, "model_copy") else Settings(
        project_root=tmp_path,
        gemini_api_key=secret,
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    logger = configure_logging(settings, log_filename="wf_privacy.log", force_reconfigure=True)
    logger.setLevel(logging.INFO)

    orchestrator = WorkflowOrchestrator(settings=settings)
    orchestrator.run_from_confirmed_profile(
        _verified_candidate(),
        JobSearchQuery(sources=[JobSource.SAMPLE], include_sample_fallback=True),
    )

    for h in logger.handlers:
        h.flush()
    log_text = (tmp_path / "logs" / "wf_privacy.log").read_text(encoding="utf-8")
    assert secret not in log_text
    assert "Alex Rivera" not in log_text

    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


def test_streamlit_workflow_dashboard_flow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr(
        "agents.resume_analyzer.get_profile_storage_dir",
        lambda settings=None: tmp_path / "candidate_profiles",
    )
    monkeypatch.setattr(
        "agents.job_research.get_jobs_storage_dir",
        lambda settings=None: tmp_path / "discovered_jobs",
    )
    monkeypatch.setattr(
        "agents.job_matcher.get_matches_storage_dir",
        lambda settings=None: tmp_path / "match_results",
    )
    monkeypatch.setattr(
        "orchestrator.workflow.get_workflow_storage_dir",
        lambda settings=None: tmp_path / "workflows",
    )

    cand = _verified_candidate()
    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.session_state["confirmed_candidate_profile"] = cand
    app_test.run(timeout=15)

    assert not app_test.exception
    assert app_test.header[0].value == "Dashboard"

    # Select Sample Data (Demo Only) and click Start Workflow
    app_test.multiselect[0].set_value(["Sample Data (Demo Only)"])
    start_buttons = [b for b in app_test.button if b.label == "Start Workflow"]
    assert start_buttons
    start_buttons[0].click().run(timeout=15)

    assert not app_test.exception
    wf_state = app_test.session_state["active_workflow_state"]
    assert wf_state.current_stage == WorkflowStage.AWAIT_JOB_SELECTION
    assert wf_state.matched_count >= 1
    assert (tmp_path / "workflows" / "latest_workflow.json").is_file()
