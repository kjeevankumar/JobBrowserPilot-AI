"""Phase 9 tests for SQLite database, JSON migration, submission safety, and Application Tracker UI."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from agents.application_submitter import (
    AdapterOutcome,
    ApplicationSubmissionAgent,
    OfficialAPISubmissionAdapter,
    PlaywrightSubmissionAdapter,
    SubmissionChannel,
    create_final_confirmation,
)
from agents.document_generator import DocumentGenerationAgent
from agents.resume_analyzer import save_confirmed_profile
from config.settings import Settings
from orchestrator.workflow import WorkflowOrchestrator, save_workflow_state
from schemas.application import (
    ApplicationStatus,
    ApprovalStatus,
    SubmissionStatus,
)
from schemas.candidate import CandidateProfile, ExperienceItem
from schemas.job import JobPosting, JobSource
from schemas.workflow import WorkflowStage
from services.application_tracker import ApplicationTracker
from services.database import SCHEMA_VERSION, DatabaseManager
from services.document_service import apply_document_edits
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


def _candidate(**overrides) -> CandidateProfile:
    base = dict(
        candidate_id="cand-sub-1",
        full_name="Alex Rivera",
        email="alex@example.com",
        phone="+1-555-010-2020",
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
        experience_years=3.0,
        source_resume_filename="alex.pdf",
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
    )
    base.update(overrides)
    return CandidateProfile(**base)


def _job(**overrides) -> JobPosting:
    base = dict(
        job_id="greenhouse:cloudco:101",
        title="Backend Python Engineer",
        company="CloudCo",
        location="Remote",
        description="Build Python and FastAPI microservices.",
        required_skills=["Python", "FastAPI"],
        job_url="https://boards.greenhouse.io/cloudco/jobs/101",
        source=JobSource.GREENHOUSE,
    )
    base.update(overrides)
    return JobPosting(**base)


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


def _setup_approved_context(tmp_path: Path):
    settings = _settings(tmp_path)
    cand = _candidate()
    job = _job()
    save_confirmed_profile(cand, settings=settings)

    doc_agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(_doc_payload())),
        settings=settings,
    )
    gen = doc_agent.generate_documents(cand, job)
    assert gen.success and gen.record is not None

    orchestrator = WorkflowOrchestrator(settings=settings)
    state = orchestrator.initialize_workflow(cand)
    state = orchestrator.transition_stage(state, WorkflowStage.REVIEW_CANDIDATE)
    state = orchestrator.transition_stage(state, WorkflowStage.RESEARCH_JOBS)
    state = orchestrator.transition_stage(state, WorkflowStage.MATCH_JOBS)
    state = orchestrator.transition_stage(state, WorkflowStage.AWAIT_JOB_SELECTION)
    pending = orchestrator.enter_approval_stage(state, job=job, documents=gen.record.documents)
    approved_state, approval_rec = orchestrator.submit_approval_decision(
        pending,
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        decision=ApprovalStatus.APPROVED,
    )
    ready_state = orchestrator.advance_to_ready_to_submit(
        approved_state,
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        approval_record=approval_rec,
    )
    confirmation = create_final_confirmation(
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        approval_record=approval_rec,
        submission_method=SubmissionChannel.OFFICIAL_API.value,
    )
    return settings, orchestrator, cand, job, gen.record, approval_rec, ready_state, confirmation


# ---------------------------------------------------------------------------
# Database & Migration Tests
# ---------------------------------------------------------------------------


def test_database_init_schema_version_fk_and_rollback(tmp_path: Path) -> None:
    db = DatabaseManager(db_path=tmp_path / "test.db")
    version = db.initialize()
    assert version == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION  # Idempotent

    with db.transaction() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    expected_tables = {
        "schema_migrations",
        "candidates",
        "workflows",
        "generated_documents",
        "approval_records",
        "applications",
        "submission_attempts",
        "application_status_history",
    }
    assert expected_tables.issubset(tables)

    # Foreign-key enforcement rejects orphaned application
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO applications (
                    application_id, candidate_id, job_id, job_title, job_source,
                    status, submission_method, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("app-bad", "missing-cand", "job-1", "Dev", "manual", "SAVED", "manual", "2026-01-01", "2026-01-01"),
            )

    # Transaction rollback reverts prior insert on exception
    with pytest.raises(RuntimeError):
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO candidates (
                    candidate_id, source_resume_filename, is_verified, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                ("cand-rollback", "cv.pdf", 1, "2026-01-01", "2026-01-01"),
            )
            raise RuntimeError("Simulated mid-transaction failure")

    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM candidates WHERE candidate_id = ?",
            ("cand-rollback",),
        ).fetchone()
        assert row is None


def test_crud_status_history_and_json_migration_idempotency(tmp_path: Path) -> None:
    settings, orchestrator, cand, job, draft, approval_rec, ready_state, _ = _setup_approved_context(tmp_path)
    tracker = ApplicationTracker(settings=settings)

    # First migration imports candidate, workflow, doc metadata, and approval preserving IDs
    rep1 = tracker.migrate_json_records()
    assert rep1.migrated_candidates == 1
    assert rep1.migrated_workflows == 1
    assert rep1.migrated_documents == 1
    assert rep1.migrated_approvals == 1
    assert rep1.failed_records == []

    # JSON backups are preserved
    assert (tmp_path / "data" / "workflows" / f"{ready_state.workflow_id}.json").is_file()
    assert (tmp_path / "data" / "approvals" / f"{approval_rec.approval_id}.json").is_file()

    # Repeat migration is safe and skips unchanged records
    rep2 = tracker.migrate_json_records()
    assert rep2.migrated_candidates == 0
    assert rep2.migrated_workflows == 0
    assert rep2.skipped_count >= 4

    # Newer DB workflow record must NOT be overwritten by older JSON
    newer_wf = ready_state.model_copy(
        update={
            "progress_message": "Newer DB state",
            "updated_at": ready_state.updated_at + timedelta(minutes=10),
        }
    )
    tracker.upsert_workflow(newer_wf)
    older_wf = ready_state.model_copy(update={"progress_message": "Older JSON state"})
    save_workflow_state(older_wf, settings=settings)
    tracker.migrate_json_records()
    loaded_wf = tracker.load_workflow_from_db(ready_state.workflow_id)
    assert loaded_wf is not None
    assert loaded_wf.progress_message == "Newer DB state"

    # Application CRUD + status history
    app = tracker.create_or_get_application(
        candidate=cand,
        job=job,
        workflow_id=ready_state.workflow_id,
        documents=draft.documents,
        approval_record=approval_rec,
    )
    tracker.update_application_status(
        app.application_id,
        ApplicationStatus.INTERVIEW,
        changed_by="candidate",
        note="Invited to technical screen",
    )
    history = tracker.get_status_history(app.application_id)
    assert [h.new_status for h in history] == [ApplicationStatus.SAVED, ApplicationStatus.INTERVIEW]


# ---------------------------------------------------------------------------
# Pre-Submission Checks & Final Confirmation Tests
# ---------------------------------------------------------------------------


def test_pre_submission_rejects_missing_stale_mismatched_and_unconfirmed(tmp_path: Path) -> None:
    settings, _, cand, job, draft, approval_rec, ready_state, confirmation = _setup_approved_context(tmp_path)
    submitter = ApplicationSubmissionAgent(settings=settings)

    # Missing candidate
    r1 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=None,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
    )
    assert r1.status == SubmissionStatus.FAILED and r1.error_category == "missing_candidate"

    # Unverified candidate
    r2 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand.model_copy(update={"is_verified": False}),
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
    )
    assert r2.status == SubmissionStatus.FAILED and r2.error_category == "unverified_candidate"

    # Missing job
    r3 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=None,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
    )
    assert r3.status == SubmissionStatus.FAILED and r3.error_category == "missing_job"

    # Missing documents
    r4 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=None,
        approval_record=approval_rec,
        confirmation=confirmation,
    )
    assert r4.status == SubmissionStatus.FAILED and r4.error_category == "missing_documents"

    # Stale documents
    r5 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents.model_copy(update={"is_stale": True}),
        approval_record=approval_rec,
        confirmation=confirmation,
    )
    assert r5.status == SubmissionStatus.FAILED and r5.error_category == "stale_documents"

    # Invalid approval
    r6 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec.model_copy(update={"decision": ApprovalStatus.REJECTED}),
        confirmation=confirmation,
    )
    assert r6.status == SubmissionStatus.FAILED and r6.error_category == "invalid_approval"

    # Mismatched document version
    r7 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec.model_copy(update={"content_version": "v-other"}),
        confirmation=confirmation,
    )
    assert r7.status == SubmissionStatus.FAILED and r7.error_category == "invalid_approval"

    # Missing final confirmation
    r8 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=None,
    )
    assert r8.status == SubmissionStatus.FAILED and r8.error_category == "missing_final_confirmation"

    # Changed job after confirmation invalidates confirmation
    changed_job = _job(title="Principal Backend Engineer")
    r9 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=changed_job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
    )
    assert r9.status == SubmissionStatus.FAILED and r9.error_category in {
        "stale_documents",
        "invalid_approval",
        "confirmation_invalidated",
    }

    # Changed document after confirmation (edited draft) invalidates confirmation
    edited = apply_document_edits(
        draft,
        cand,
        job,
        new_resume_summary="Edited summary",
        new_cover_letter_text="Dear CloudCo Hiring Team,\n\nEdited text.",
        settings=settings,
    )
    r10 = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=edited.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
    )
    assert r10.status == SubmissionStatus.FAILED


# ---------------------------------------------------------------------------
# Submission Outcomes, Uncertain Reconciliation & Duplicate Prevention
# ---------------------------------------------------------------------------


def test_successful_mocked_official_api_submission_and_duplicate_block(tmp_path: Path) -> None:
    settings, _, cand, job, draft, approval_rec, ready_state, confirmation = _setup_approved_context(tmp_path)

    def api_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"confirmation_id": "GH-CONF-9988", "status": "submitted"})

    tracker = ApplicationTracker(settings=settings)
    api_adapter = OfficialAPISubmissionAdapter(
        endpoint_resolver=lambda j: ("https://api.example.com/apply", {"Authorization": "Bearer test"}),
        client=httpx.Client(transport=httpx.MockTransport(api_handler)),
    )
    submitter = ApplicationSubmissionAgent(
        tracker=tracker,
        official_api_adapter=api_adapter,
        settings=settings,
    )
    orchestrator = WorkflowOrchestrator(
        settings=settings,
        application_tracker=tracker,
        application_submitter=submitter,
    )

    final_state, res = orchestrator.execute_submission_step(
        ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
        channel=SubmissionChannel.OFFICIAL_API,
    )

    assert res.status == SubmissionStatus.SUBMITTED
    assert res.provider_confirmation == "GH-CONF-9988"
    assert final_state.current_stage == WorkflowStage.COMPLETED
    assert res.application is not None
    assert res.application.status == ApplicationStatus.SUBMITTED

    # Duplicate submission attempt must be blocked
    dup_res = submitter.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
        channel=SubmissionChannel.OFFICIAL_API,
    )
    assert dup_res.status == SubmissionStatus.FAILED
    assert dup_res.error_category == "duplicate_or_uncertain_attempt"


def test_provider_failure_and_uncertain_result_and_reconciliation(tmp_path: Path) -> None:
    settings, _, cand, job, draft, approval_rec, ready_state, confirmation = _setup_approved_context(tmp_path)
    tracker = ApplicationTracker(settings=settings)

    # 1. Provider HTTP 400 failure -> FAILED
    def bad_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad payload"})

    sub_fail = ApplicationSubmissionAgent(
        tracker=tracker,
        official_api_adapter=OfficialAPISubmissionAdapter(
            endpoint_resolver=lambda j: ("https://api.example.com/apply", {}),
            client=httpx.Client(transport=httpx.MockTransport(bad_request)),
        ),
        settings=settings,
    )
    orch_fail = WorkflowOrchestrator(
        settings=settings,
        application_tracker=tracker,
        application_submitter=sub_fail,
    )
    failed_state, fail_res = orch_fail.execute_submission_step(
        ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
        channel=SubmissionChannel.OFFICIAL_API,
    )
    assert fail_res.status == SubmissionStatus.FAILED
    assert failed_state.current_stage == WorkflowStage.FAILED

    # 2. Timeout after dispatch -> UNKNOWN (pauses, blocks auto-retry until reconciled)
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out waiting for response")

    sub_unknown = ApplicationSubmissionAgent(
        tracker=tracker,
        official_api_adapter=OfficialAPISubmissionAdapter(
            endpoint_resolver=lambda j: ("https://api.example.com/apply", {}),
            client=httpx.Client(transport=httpx.MockTransport(timeout_handler)),
        ),
        settings=settings,
    )
    orch_unknown = WorkflowOrchestrator(
        settings=settings,
        application_tracker=tracker,
        application_submitter=sub_unknown,
    )
    uncertain_state, unc_res = orch_unknown.execute_submission_step(
        ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
        channel=SubmissionChannel.OFFICIAL_API,
    )
    assert unc_res.status == SubmissionStatus.UNKNOWN
    assert unc_res.attempt is not None
    assert uncertain_state.current_stage == WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF

    # Duplicate retry while UNKNOWN is blocked
    blocked_retry = sub_unknown.submit_application(
        workflow_state=ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
        channel=SubmissionChannel.OFFICIAL_API,
    )
    assert blocked_retry.error_category == "duplicate_or_uncertain_attempt"

    # Reconcile UNKNOWN -> SUBMITTED
    reconciled = tracker.reconcile_uncertain_attempt(
        unc_res.attempt.attempt_id,
        resolved_status=SubmissionStatus.SUBMITTED,
        provider_confirmation="CONF-EMAIL-123",
    )
    assert reconciled.result_status == SubmissionStatus.SUBMITTED
    app = tracker.get_application(unc_res.application.application_id)  # type: ignore[union-attr]
    assert app is not None and app.status == ApplicationStatus.SUBMITTED


def test_manual_handoff_and_playwright_captcha_guard(tmp_path: Path) -> None:
    settings, _, cand, job, draft, approval_rec, ready_state, confirmation = _setup_approved_context(tmp_path)
    tracker = ApplicationTracker(settings=settings)

    # Permitted domain flow detecting CAPTCHA falls back safely to MANUAL_HANDOFF
    pw_adapter = PlaywrightSubmissionAdapter(
        permitted_domains={"boards.greenhouse.io"},
        flow_handler=lambda c, j, d: AdapterOutcome(
            status=SubmissionStatus.MANUAL_HANDOFF,
            manual_handoff_url=j.job_url,
            error_category="captcha_or_auth_gate_detected",
            error_message="CAPTCHA detected; manual submission required.",
        ),
    )
    submitter = ApplicationSubmissionAgent(
        tracker=tracker,
        playwright_adapter=pw_adapter,
        settings=settings,
    )
    orchestrator = WorkflowOrchestrator(
        settings=settings,
        application_tracker=tracker,
        application_submitter=submitter,
    )

    tracked_state, res = orchestrator.execute_submission_step(
        ready_state,
        candidate=cand,
        job=job,
        documents=draft.documents,
        approval_record=approval_rec,
        confirmation=confirmation,
        channel=SubmissionChannel.PLAYWRIGHT,
    )

    assert res.status == SubmissionStatus.MANUAL_HANDOFF
    assert res.manual_handoff_url == job.job_url
    assert len(res.approved_documents) == 2
    assert tracked_state.current_stage == WorkflowStage.TRACK_APPLICATION
    assert res.application is not None
    assert res.application.status == ApplicationStatus.MANUAL_SUBMISSION_REQUIRED

    # Workflow reload from SQLite
    reloaded = tracker.load_workflow_from_db(tracked_state.workflow_id)
    assert reloaded is not None
    assert reloaded.current_stage == WorkflowStage.TRACK_APPLICATION
    assert reloaded.application_id == res.application.application_id


def test_streamlit_application_tracker_and_confirmation_flow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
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

    _, _, cand, job, draft, approval_rec, ready_state, _ = _setup_approved_context(tmp_path)

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.session_state["confirmed_candidate_profile"] = cand
    app_test.session_state["discovered_jobs"] = [job]
    app_test.session_state["active_workflow_state"] = ready_state
    app_test.session_state[f"doc_draft_{job.job_id}"] = draft
    app_test.session_state[f"approval_record_{job.job_id}"] = approval_rec
    app_test.run(timeout=15)

    app_test.sidebar.radio[0].set_value("Application Tracker").run(timeout=15)
    assert not app_test.exception
    assert app_test.header[0].value == "Application Tracker"

    # Attempt submit without checking final confirmation -> must block
    submit_btn = [b for b in app_test.button if "Submit / Prepare" in b.label][0]
    submit_btn.click().run(timeout=15)
    assert any("Final confirmation checkbox" in e.value for e in app_test.error)

    # Check final confirmation and execute Manual Handoff
    app_test.checkbox[0].check()
    submit_btn = [b for b in app_test.button if "Submit / Prepare" in b.label][0]
    submit_btn.click().run(timeout=15)

    assert not app_test.exception
    last_res = app_test.session_state["last_submission_result"]
    assert last_res.status == SubmissionStatus.MANUAL_HANDOFF

    # Verify persisted in SQLite
    tracker = ApplicationTracker(settings=_settings(tmp_path))
    apps = tracker.list_applications(cand.candidate_id)
    assert len(apps) == 1
    assert apps[0].status == ApplicationStatus.MANUAL_SUBMISSION_REQUIRED
