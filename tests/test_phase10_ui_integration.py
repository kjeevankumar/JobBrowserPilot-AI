"""Phase 10 tests for complete Streamlit UI integration, state persistence, and error handling."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from agents.document_generator import DocumentGenerationAgent
from agents.job_matcher import JobMatchingAgent, save_match_results
from agents.job_research import save_discovered_jobs
from agents.resume_analyzer import save_confirmed_profile
from config.settings import Settings
from orchestrator.workflow import WorkflowOrchestrator
from schemas.application import ApplicationStatus, ApprovalStatus
from schemas.candidate import CandidateProfile, ExperienceItem
from schemas.job import JobPosting, JobSource
from schemas.workflow import WorkflowStage
from services.application_tracker import ApplicationTracker
from services.gemini_service import GeminiService


class _MockModelsAPI:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def get(self, model: str):
        return SimpleNamespace(name=model)

    def generate_content(self, model: str, contents: str, config):
        return SimpleNamespace(text=json.dumps(self._payload), parsed=None)


class _MockClient:
    def __init__(self, payload: dict) -> None:
        self.models = _MockModelsAPI(payload)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=tmp_path,
        gemini_api_key="AIzaSyMockKey1234567890123456",
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )


def _patch_storage(monkeypatch, tmp_path: Path, *, set_db_env: bool = True) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GEMINI_MODEL", "")
    if set_db_env:
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data" / "browserpilot.db"))
    monkeypatch.setattr(
        "agents.resume_analyzer.get_profile_storage_dir",
        lambda settings=None: tmp_path / "data" / "candidate_profiles",
    )
    monkeypatch.setattr(
        "agents.job_research.get_jobs_storage_dir",
        lambda settings=None: tmp_path / "data" / "discovered_jobs",
    )
    monkeypatch.setattr(
        "agents.job_matcher.get_matches_storage_dir",
        lambda settings=None: tmp_path / "data" / "match_results",
    )
    monkeypatch.setattr(
        "services.document_service.get_generated_docs_storage_dir",
        lambda settings=None: tmp_path / "storage" / "generated_documents",
    )
    monkeypatch.setattr(
        "services.document_service.get_docs_metadata_dir",
        lambda settings=None: tmp_path / "data" / "generated_documents",
    )
    monkeypatch.setattr(
        "services.approval_service.get_approvals_storage_dir",
        lambda settings=None: tmp_path / "data" / "approvals",
    )
    monkeypatch.setattr(
        "orchestrator.workflow.get_workflow_storage_dir",
        lambda settings=None: tmp_path / "data" / "workflows",
    )


def _candidate(verified: bool = True) -> CandidateProfile:
    return CandidateProfile(
        candidate_id="cand-ui-1",
        full_name="Alex Rivera",
        email="alex@example.com",
        target_role="Backend Python Engineer",
        preferred_location="Remote",
        experience_years=3.0,
        technical_skills=["Python", "FastAPI", "PostgreSQL"],
        experience=[
            ExperienceItem(
                company="Northstar Labs",
                title="Software Engineer",
                start_date="Jan 2022",
                end_date="Jan 2025",
                responsibilities=["Built FastAPI services."],
            )
        ],
        source_resume_filename="alex.pdf",
        is_verified=verified,
        verified_at=datetime.now(timezone.utc) if verified else None,
    )


def _job() -> JobPosting:
    return JobPosting(
        job_id="greenhouse:cloudco:101",
        title="Backend Python Engineer",
        company="CloudCo",
        location="Remote",
        description="Build Python and FastAPI microservices.",
        required_skills=["Python", "FastAPI"],
        job_url="https://boards.greenhouse.io/cloudco/jobs/101",
        source=JobSource.GREENHOUSE,
    )


def _doc_payload() -> dict:
    return {
        "tailored_summary": "Backend engineer with 3 years of experience in Python and FastAPI.",
        "prioritized_skills": ["Python", "FastAPI", "PostgreSQL"],
        "tailored_experience": [
            {
                "company": "Northstar Labs",
                "title": "Software Engineer",
                "bullets": ["Built FastAPI services."],
            }
        ],
        "tailored_projects": [],
        "cover_letter_subject": "Application for Backend Python Engineer at CloudCo",
        "cover_letter_paragraphs": [
            "Dear CloudCo Hiring Team,",
            "I am applying for Backend Python Engineer at CloudCo with 3 years of experience in Python and FastAPI.",
        ],
        "suggested_wording_notes": ["Prioritized Python and FastAPI."],
        "missing_information_notes": [],
    }


def test_startup_navigation_all_pages_and_missing_gemini_config(
    tmp_path: Path, monkeypatch
) -> None:
    _patch_storage(monkeypatch, tmp_path)
    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=15)

    assert not app_test.exception
    expected_pages = [
        "Dashboard",
        "Candidate Profile",
        "Discover Jobs",
        "Match Results",
        "Documents & Approval",
        "Application Tracker",
        "Settings / API Status",
    ]
    for page in expected_pages:
        app_test.sidebar.radio[0].set_value(page).run(timeout=15)
        assert not app_test.exception
        assert app_test.header[0].value == page

    # Missing Gemini config warning is visible on Settings / API Status
    assert any("Gemini credentials are not configured" in w.value for w in app_test.warning)


def test_dashboard_displays_real_persisted_metrics_and_workflow_reload(
    tmp_path: Path, monkeypatch
) -> None:
    _patch_storage(monkeypatch, tmp_path)
    settings = _settings(tmp_path)
    cand = _candidate(verified=True)
    job = _job()
    save_confirmed_profile(cand, settings=settings)
    save_discovered_jobs([job], settings=settings)

    matches = JobMatchingAgent().rank_and_filter(cand, [job])
    save_match_results(matches, settings=settings)

    doc_agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(_doc_payload())),
        settings=settings,
    )
    gen = doc_agent.generate_documents(cand, job)
    assert gen.record is not None

    orch = WorkflowOrchestrator(settings=settings)
    wf = orch.initialize_workflow(cand)
    wf = orch.transition_stage(wf, WorkflowStage.REVIEW_CANDIDATE)
    wf = orch.transition_stage(wf, WorkflowStage.RESEARCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.MATCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.AWAIT_JOB_SELECTION)
    wf = orch.enter_approval_stage(wf, job=job, documents=gen.record.documents)

    tracker = ApplicationTracker(settings=settings)
    app_rec = tracker.create_or_get_application(
        candidate=cand,
        job=job,
        workflow_id=wf.workflow_id,
        documents=gen.record.documents,
    )
    tracker.update_application_status(
        app_rec.application_id, ApplicationStatus.SUBMITTED, changed_by="submitter"
    )

    # Fresh AppTest with empty session_state must reload persisted records from disk/SQLite
    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=15)
    assert not app_test.exception

    metrics_by_label = {m.label: m.value for m in app_test.metric}
    assert metrics_by_label["Candidate Profile"] == "Verified"
    assert metrics_by_label["Workflow Stage"] == "PENDING_HUMAN_APPROVAL"
    assert metrics_by_label["Jobs Discovered"] == "1"
    assert metrics_by_label["Matched Jobs"] == "1"
    assert metrics_by_label["Document Sets"] == "1"
    assert metrics_by_label["Submitted"] == "1"
    assert metrics_by_label["Awaiting Action"] == "0"
    assert app_test.session_state["active_workflow_state"].workflow_id == wf.workflow_id


def test_matching_job_selection_flows_into_documents_and_invalidation(
    tmp_path: Path, monkeypatch
) -> None:
    _patch_storage(monkeypatch, tmp_path)
    settings = _settings(tmp_path)
    cand = _candidate(verified=True)
    job = _job()
    save_confirmed_profile(cand, settings=settings)
    save_discovered_jobs([job], settings=settings)

    doc_agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(_doc_payload())),
        settings=settings,
    )
    gen = doc_agent.generate_documents(cand, job)
    assert gen.record is not None

    orch = WorkflowOrchestrator(settings=settings)
    wf = orch.initialize_workflow(cand)
    wf = orch.transition_stage(wf, WorkflowStage.REVIEW_CANDIDATE)
    wf = orch.transition_stage(wf, WorkflowStage.RESEARCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.MATCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.AWAIT_JOB_SELECTION)

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=15)

    # Compute matches and select job
    app_test.sidebar.radio[0].set_value("Match Results").run(timeout=15)
    compute_btn = [b for b in app_test.button if "Compute" in b.label][0]
    compute_btn.click().run(timeout=15)
    select_btn = [b for b in app_test.button if "Select for Documents" in b.label][0]
    select_btn.click().run(timeout=15)

    assert app_test.session_state["selected_job_id_for_docs"] == job.job_id
    assert app_test.session_state["active_workflow_state"].selected_job_id == job.job_id

    # Navigate to Documents & Approval, approve, then edit -> approval must invalidate
    app_test.sidebar.radio[0].set_value("Documents & Approval").run(timeout=15)
    approve_btn = [b for b in app_test.button if b.label == "Approve Exact Version"][0]
    approve_btn.click().run(timeout=15)
    assert app_test.session_state["active_workflow_state"].current_stage == WorkflowStage.READY_TO_SUBMIT

    cover_box = [ta for ta in app_test.text_area if ta.label == "Cover Letter Body"][0]
    cover_box.set_value("Dear CloudCo Hiring Team,\n\nEdited cover letter text after approval.")
    save_btn = [b for b in app_test.button if "Save Edits" in b.label][0]
    save_btn.click().run(timeout=15)

    assert app_test.session_state["active_workflow_state"].approval_granted is False
    assert (
        app_test.session_state[f"approval_record_{job.job_id}"].decision
        == ApprovalStatus.INVALIDATED
    )
    assert any("INVALIDATED" in e.value for e in app_test.error)


def test_tracker_manual_status_update_and_database_unavailable_handling(
    tmp_path: Path, monkeypatch
) -> None:
    _patch_storage(monkeypatch, tmp_path)
    settings = _settings(tmp_path)
    cand = _candidate(verified=True)
    job = _job()
    tracker = ApplicationTracker(settings=settings)
    app_rec = tracker.create_or_get_application(candidate=cand, job=job)

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=15)

    app_test.sidebar.radio[0].set_value("Application Tracker").run(timeout=15)
    assert not app_test.exception

    # Update status manually in tracker UI
    status_box = [sb for sb in app_test.selectbox if sb.label == "New Status"][0]
    status_box.set_value(ApplicationStatus.INTERVIEW.value)
    upd_btn = [b for b in app_test.button if b.label == "Update Application Status"][0]
    upd_btn.click().run(timeout=15)

    assert not app_test.exception
    reloaded_app = tracker.get_application(app_rec.application_id)
    assert reloaded_app is not None
    assert reloaded_app.status == ApplicationStatus.INTERVIEW

    # Simulate unavailable SQLite database by pointing DATABASE_PATH under a regular file
    blocker_file = tmp_path / "blocker_file"
    blocker_file.write_text("not-a-directory", encoding="utf-8")
    monkeypatch.setenv("DATABASE_PATH", str(blocker_file / "browserpilot.db"))

    bad_db_app = AppTest.from_file(app_path)
    bad_db_app.run(timeout=15)
    assert not bad_db_app.exception
    assert any("SQLite database unavailable" in e.value for e in bad_db_app.error)

    bad_db_app.sidebar.radio[0].set_value("Application Tracker").run(timeout=15)
    assert not bad_db_app.exception
    assert any("SQLite database unavailable" in e.value for e in bad_db_app.error)

    bad_db_app.sidebar.radio[0].set_value("Settings / API Status").run(timeout=15)
    assert not bad_db_app.exception
    assert any("Database diagnostics reported an error" in e.value for e in bad_db_app.error)
