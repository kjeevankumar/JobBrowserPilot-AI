"""Phase 13 tests: session auto-cleanup on close, navigation buttons, and smooth E2E flow."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from streamlit.testing.v1 import AppTest

from agents.application_submitter import (
    ApplicationSubmissionAgent,
    SubmissionChannel,
    create_final_confirmation,
)
from agents.document_generator import DocumentGenerationAgent
from config.settings import Settings
from orchestrator.workflow import WorkflowOrchestrator
from schemas.application import ApprovalStatus, SubmissionStatus
from schemas.candidate import CandidateProfile, ExperienceItem
from schemas.job import JobPosting, JobSource
from schemas.workflow import WorkflowStage
from services.cleanup_service import (
    clear_runtime_workspace,
    is_live_streamlit_session,
)
from services.gemini_service import GeminiService


def _settings(tmp_path: Path) -> Settings:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="AIzaSyMockKey1234567890123456",
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    settings.ensure_directories()
    return settings


def _doc_payload(title: str, company: str) -> dict:
    return {
        "tailored_summary": "Backend Python Engineer with FastAPI experience.",
        "prioritized_skills": ["Python", "FastAPI"],
        "tailored_experience": [
            {
                "company": "Northstar Labs",
                "title": "Software Engineer",
                "bullets": ["Built FastAPI services."],
            }
        ],
        "tailored_projects": [],
        "cover_letter_subject": f"Application for {title} at {company}",
        "cover_letter_paragraphs": [
            f"Dear {company} Hiring Team,",
            f"I am applying for {title} at {company} with Python and FastAPI skills.",
        ],
        "suggested_wording_notes": ["Prioritized Python and FastAPI."],
        "missing_information_notes": [],
    }


def _candidate() -> CandidateProfile:
    return CandidateProfile(
        candidate_id="cand-p13",
        full_name="Alex Rivera",
        email="alex@example.com",
        target_role="Backend Python Engineer",
        preferred_location="Remote",
        experience_years=3.0,
        technical_skills=["Python", "FastAPI"],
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
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
    )


def test_clear_runtime_workspace_cleans_data_and_preserves_gitkeep(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert is_live_streamlit_session() is False

    # Seed files across every runtime directory and .gitkeep
    (tmp_path / "data" / ".gitkeep").write_text("", encoding="utf-8")
    (settings.resumes_dir / ".gitkeep").write_text("", encoding="utf-8")
    (settings.generated_documents_dir / ".gitkeep").write_text("", encoding="utf-8")

    (tmp_path / "data" / "candidate_profiles").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "candidate_profiles" / "confirmed_candidate_profile.json").write_text("{}", encoding="utf-8")
    (tmp_path / "data" / "discovered_jobs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "discovered_jobs" / "jobs.json").write_text("[]", encoding="utf-8")
    (tmp_path / "data" / "match_results").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "match_results" / "matches.json").write_text("{}", encoding="utf-8")
    (tmp_path / "data" / "workflows").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "workflows" / "latest_workflow.json").write_text("{}", encoding="utf-8")
    (tmp_path / "data" / "demo").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "demo" / "sample.json").write_text("{}", encoding="utf-8")
    (settings.resumes_dir / "resume.pdf").write_bytes(b"pdf")
    (settings.generated_documents_dir / "tailored.docx").write_bytes(b"docx")

    report = clear_runtime_workspace(settings, include_demo=True, reinit_db=True)
    assert report["removed_entries"] >= 7

    assert (tmp_path / "data" / ".gitkeep").is_file()
    assert (settings.resumes_dir / ".gitkeep").is_file()
    assert (settings.generated_documents_dir / ".gitkeep").is_file()
    assert not (tmp_path / "data" / "candidate_profiles" / "confirmed_candidate_profile.json").exists()
    assert not (tmp_path / "data" / "discovered_jobs" / "jobs.json").exists()
    assert not (tmp_path / "data" / "match_results" / "matches.json").exists()
    assert not (tmp_path / "data" / "workflows" / "latest_workflow.json").exists()
    assert not (tmp_path / "data" / "demo").exists()
    assert not (settings.resumes_dir / "resume.pdf").exists()
    assert not (settings.generated_documents_dir / "tailored.docx").exists()
    assert settings.database_path.is_file()


def test_manual_job_without_url_allows_manual_handoff(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    cand = _candidate()
    job = JobPosting(
        job_id="manual:no-url-1",
        title="Backend Python Engineer",
        company="LocalCo",
        location="Remote",
        description="Build Python and FastAPI APIs.",
        required_skills=["Python", "FastAPI"],
        job_url=None,
        source=JobSource.MANUAL,
    )
    mock_client = SimpleNamespace(
        models=SimpleNamespace(
            get=lambda model: SimpleNamespace(name=model),
            generate_content=lambda **kw: SimpleNamespace(
                text=json.dumps(_doc_payload(job.title, job.company or "LocalCo")),
                parsed=None,
            ),
        )
    )
    doc_agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=mock_client),
        settings=settings,
    )
    gen = doc_agent.generate_documents(cand, job)
    assert gen.success and gen.record is not None

    orch = WorkflowOrchestrator(settings=settings)
    wf = orch.initialize_workflow(cand)
    wf = orch.transition_stage(wf, WorkflowStage.REVIEW_CANDIDATE)
    wf = orch.transition_stage(wf, WorkflowStage.RESEARCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.MATCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.AWAIT_JOB_SELECTION)
    wf = orch.enter_approval_stage(wf, job=job, documents=gen.record.documents)
    wf, approval = orch.submit_approval_decision(
        wf,
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        decision=ApprovalStatus.APPROVED,
    )
    wf = orch.advance_to_ready_to_submit(
        wf,
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        approval_record=approval,
    )
    conf = create_final_confirmation(
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        approval_record=approval,
        submission_method=SubmissionChannel.MANUAL_HANDOFF.value,
    )

    submitter = ApplicationSubmissionAgent(settings=settings)
    res = submitter.submit_application(
        workflow_state=wf,
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        approval_record=approval,
        confirmation=conf,
        channel=SubmissionChannel.MANUAL_HANDOFF,
    )
    assert res.status == SubmissionStatus.MANUAL_HANDOFF
    assert res.application is not None


def test_ui_quick_navigation_buttons_and_switching_jobs_without_error(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data" / "browserpilot.db"))
    base = _settings(tmp_path)
    monkeypatch.setattr("app.load_settings", lambda *args, **kwargs: base)
    monkeypatch.setattr("config.settings.load_settings", lambda *args, **kwargs: base)

    cand = _candidate()
    job1 = JobPosting(
        job_id="gh:co1:1",
        title="Backend Python Engineer",
        company="CoOne",
        location="Remote",
        description="Python and FastAPI",
        required_skills=["Python", "FastAPI"],
        job_url="https://boards.greenhouse.io/co1/jobs/1",
        source=JobSource.GREENHOUSE,
    )
    job2 = JobPosting(
        job_id="gh:co2:2",
        title="AI Platform Engineer",
        company="CoTwo",
        location="Remote",
        description="Python and FastAPI",
        required_skills=["Python", "FastAPI"],
        job_url="https://boards.greenhouse.io/co2/jobs/2",
        source=JobSource.GREENHOUSE,
    )

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=20)
    assert not app_test.exception

    # Quick action button on Dashboard navigates cleanly to Candidate Profile
    cand_btn = [b for b in app_test.button if "Upload Resume" in b.label][0]
    cand_btn.click().run(timeout=20)
    assert not app_test.exception
    assert app_test.header[0].value == "Candidate Profile"

    # Seed verified candidate + two jobs + READY_TO_SUBMIT workflow for job1, then switch to job2
    mock_client = SimpleNamespace(
        models=SimpleNamespace(
            get=lambda model: SimpleNamespace(name=model),
            generate_content=lambda **kw: SimpleNamespace(
                text=json.dumps(_doc_payload(job1.title, job1.company or "CoOne")),
                parsed=None,
            ),
        )
    )
    doc_agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=base, client=mock_client),
        settings=base,
    )
    gen1 = doc_agent.generate_documents(cand, job1)
    gen2 = doc_agent.generate_documents(cand, job2)
    assert gen1.record is not None and gen2.record is not None

    orch = WorkflowOrchestrator(settings=base)
    wf = orch.initialize_workflow(cand)
    wf = orch.transition_stage(wf, WorkflowStage.REVIEW_CANDIDATE)
    wf = orch.transition_stage(wf, WorkflowStage.RESEARCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.MATCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.AWAIT_JOB_SELECTION)
    wf = orch.enter_approval_stage(wf, job=job1, documents=gen1.record.documents)
    wf, appr1 = orch.submit_approval_decision(
        wf, candidate=cand, job=job1, documents=gen1.record.documents, decision=ApprovalStatus.APPROVED
    )
    wf = orch.advance_to_ready_to_submit(
        wf, candidate=cand, job=job1, documents=gen1.record.documents, approval_record=appr1
    )

    app_test.session_state["confirmed_candidate_profile"] = cand
    app_test.session_state["discovered_jobs"] = [job1, job2]
    app_test.session_state["active_workflow_state"] = wf
    app_test.session_state["selected_job_id_for_docs"] = job2.job_id
    app_test.session_state[f"doc_draft_{job2.job_id}"] = gen2.record
    app_test.sidebar.radio[0].set_value("Documents & Approval").run(timeout=20)
    assert not app_test.exception
    assert app_test.header[0].value == "Documents & Approval"

    # Approving job2 after job1 was READY_TO_SUBMIT must succeed without InvalidTransitionError
    approve_btn = [b for b in app_test.button if b.label == "Approve Exact Version"][0]
    approve_btn.click().run(timeout=20)
    assert not app_test.exception
    assert app_test.session_state["active_workflow_state"].selected_job_id == job2.job_id
    assert app_test.session_state["active_workflow_state"].current_stage == WorkflowStage.READY_TO_SUBMIT

    # Clean Data & Start Fresh sidebar button resets session state cleanly
    clean_btn = [b for b in app_test.button if b.label == "Clean Data & Start Fresh"][0]
    clean_btn.click().run(timeout=20)
    assert not app_test.exception
    assert app_test.header[0].value == "Dashboard"
    assert app_test.session_state.get("confirmed_candidate_profile") is None
