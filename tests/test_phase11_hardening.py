"""Phase 11 security, reliability, concurrency, and hardening regression tests."""

from __future__ import annotations

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from agents.application_submitter import (
    ApplicationSubmissionAgent,
    PlaywrightSubmissionAdapter,
    SubmissionChannel,
    create_final_confirmation,
    validate_submission_preconditions,
)
from agents.document_generator import DocumentGenerationAgent
from agents.job_matcher import load_match_results
from agents.job_research import load_discovered_jobs
from agents.resume_analyzer import load_confirmed_profile, save_confirmed_profile
from config.settings import Settings, configure_logging, ensure_contained_path
from orchestrator.workflow import (
    WorkflowOrchestrator,
    WorkflowPersistenceError,
    load_workflow_state,
    save_workflow_state,
)
from schemas.application import ApplicationStatus, ApprovalStatus, SubmissionStatus
from schemas.candidate import CandidateProfile, ExperienceItem
from schemas.job import JobPosting, JobSource
from schemas.workflow import WorkflowStage, WorkflowState
from services.application_tracker import ApplicationTracker
from services.approval_service import load_approval_record, save_approval_record
from services.database import DatabaseManager
from services.document_service import is_safe_generated_doc_path, load_document_draft_record
from services.gemini_service import GeminiService
from services.job_sources import ManualJobSource, is_safe_public_url
from services.resume_parser import parse_resume_bytes


def _settings(tmp_path: Path, api_key: str = "AIzaSyMockKey1234567890123456") -> Settings:
    return Settings(
        project_root=tmp_path,
        gemini_api_key=api_key,
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )


def _cand(cid: str = "cand-sec-1") -> CandidateProfile:
    return CandidateProfile(
        candidate_id=cid,
        full_name="Alex Rivera",
        email="alex@example.com",
        technical_skills=["Python", "FastAPI"],
        experience=[
            ExperienceItem(
                company="Northstar Labs",
                title="Software Engineer",
                start_date="Jan 2022",
                end_date="Jan 2025",
            )
        ],
        experience_years=3.0,
        source_resume_filename="alex.pdf",
        is_verified=True,
    )


def _job(jid: str = "greenhouse:cloudco:101") -> JobPosting:
    return JobPosting(
        job_id=jid,
        title="Backend Python Engineer",
        company="CloudCo",
        location="Remote",
        description="Python and FastAPI services.",
        required_skills=["Python", "FastAPI"],
        job_url="https://boards.greenhouse.io/cloudco/jobs/101",
        source=JobSource.GREENHOUSE,
    )


# ---------------------------------------------------------------------------
# 1. SSRF & URL Safety Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://127.0.0.1:8080/admin",
        "http://localhost:5000/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/secret",
        "http://192.168.1.1/router",
        "http://[::1]:8000/",
        "https://user:pass@example.com/jobs/1",
        "http://metadata.internal/token",
        "file:///etc/passwd",
    ],
)
def test_ssrf_blocks_internal_loopback_and_credentialed_urls(unsafe_url: str) -> None:
    ok, err = is_safe_public_url(unsafe_url, resolve_dns=False)
    assert ok is False
    assert err

    manual = ManualJobSource()
    title, text, fetch_err = manual.fetch_public_url(unsafe_url)
    assert title is None
    assert text is None
    assert fetch_err


def test_ssrf_blocks_dns_resolving_to_private_ip(monkeypatch) -> None:
    monkeypatch.setattr(
        "services.job_sources.socket.getaddrinfo",
        lambda host, port: [(2, 1, 6, "", ("127.0.0.1", port))],
    )
    ok, err = is_safe_public_url("https://rebind.example.com/job", resolve_dns=True)
    assert ok is False
    assert "private or loopback" in (err or "").lower()


def test_playwright_adapter_rejects_unsafe_url() -> None:
    adapter = PlaywrightSubmissionAdapter(permitted_domains={"localhost"})
    outcome = adapter.submit(
        candidate=_cand(),
        job=_job().model_copy(update={"job_url": "http://localhost:8501/apply"}),
        documents=None,  # type: ignore[arg-type]
    )
    assert outcome.status == SubmissionStatus.MANUAL_HANDOFF
    assert outcome.error_category == "unsafe_target_url"


# ---------------------------------------------------------------------------
# 2. Path Traversal, Containment & Malicious Filenames
# ---------------------------------------------------------------------------


def test_path_containment_and_traversal_sanitization(tmp_path: Path) -> None:
    base = tmp_path / "safe"
    base.mkdir()
    with pytest.raises(ValueError):
        ensure_contained_path(base, base / ".." / "escape.txt")

    settings = _settings(tmp_path)
    # Traversal IDs in candidate/workflow/approval must stay inside their data dirs
    evil_cand = _cand(cid="../../outside_cand")
    saved_cand = save_confirmed_profile(evil_cand, settings=settings)
    assert saved_cand.resolve().is_relative_to((tmp_path / "data" / "candidate_profiles").resolve())

    evil_wf = WorkflowState(workflow_id="../../outside_wf")
    saved_wf = save_workflow_state(evil_wf, settings=settings)
    assert saved_wf.resolve().is_relative_to((tmp_path / "data" / "workflows").resolve())
    assert load_workflow_state("../../outside_wf", settings=settings) is not None

    from schemas.application import ApprovalRecord

    evil_app = ApprovalRecord(
        approval_id="../../outside_app",
        workflow_id="wf-1",
        candidate_id="c-1",
        job_id="j-1",
        document_id="d-1",
        content_version="v-1",
    )
    saved_app = save_approval_record(evil_app, settings=settings)
    assert saved_app.resolve().is_relative_to((tmp_path / "data" / "approvals").resolve())
    assert load_approval_record(approval_id="../../outside_app", settings=settings) is not None

    # Malicious upload filename is stripped to basename
    res = parse_resume_bytes(b"not-a-pdf", "../../evil_dir/malicious.txt")
    assert res.metadata.filename == "malicious.txt"


def test_submission_blocks_tampered_document_paths(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    cand = _cand()
    job = _job()
    payload = {
        "tailored_summary": "Backend engineer with Python and FastAPI.",
        "prioritized_skills": ["Python", "FastAPI"],
        "tailored_experience": [],
        "tailored_projects": [],
        "cover_letter_subject": "Application",
        "cover_letter_paragraphs": [
            "Dear CloudCo Hiring Team,",
            "Applying for Backend Python Engineer at CloudCo.",
        ],
        "suggested_wording_notes": [],
        "missing_information_notes": [],
    }
    doc_agent = DocumentGenerationAgent(
        gemini_service=GeminiService(
            settings=settings,
            client=SimpleNamespace(
                models=SimpleNamespace(
                    get=lambda model: SimpleNamespace(name=model),
                    generate_content=lambda **kw: SimpleNamespace(
                        text=json.dumps(payload), parsed=None
                    ),
                )
            ),
        ),
        settings=settings,
    )
    gen = doc_agent.generate_documents(cand, job)
    assert gen.record is not None

    # Create an outside file that an attacker might try to point cover_letter_path to
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP_SECRET", encoding="utf-8")

    assert is_safe_generated_doc_path(str(outside_secret), settings.generated_documents_dir) is False
    tampered_docs = gen.record.documents.model_copy(
        update={"cover_letter_path": str(outside_secret)}
    )

    orch = WorkflowOrchestrator(settings=settings)
    wf = orch.initialize_workflow(cand)
    wf = orch.transition_stage(wf, WorkflowStage.REVIEW_CANDIDATE)
    wf = orch.transition_stage(wf, WorkflowStage.RESEARCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.MATCH_JOBS)
    wf = orch.transition_stage(wf, WorkflowStage.AWAIT_JOB_SELECTION)
    pending = orch.enter_approval_stage(wf, job=job, documents=tampered_docs)
    approved_wf, approval_rec = orch.submit_approval_decision(
        pending, candidate=cand, job=job, documents=tampered_docs, decision=ApprovalStatus.APPROVED
    )
    conf = create_final_confirmation(
        candidate=cand,
        job=job,
        documents=tampered_docs,
        approval_record=approval_rec,
        submission_method=SubmissionChannel.MANUAL_HANDOFF.value,
    )

    ok, err_cat, _ = validate_submission_preconditions(
        workflow_state=approved_wf,
        candidate=cand,
        job=job,
        documents=tampered_docs,
        approval_record=approval_rec,
        confirmation=conf,
        allowed_docs_dir=settings.generated_documents_dir,
    )
    assert ok is False
    assert err_cat == "unsafe_document_path"


# ---------------------------------------------------------------------------
# 3. Secret & Bearer Token Log Redaction
# ---------------------------------------------------------------------------


def test_logging_redacts_secrets_and_bearer_tokens_in_tracebacks(tmp_path: Path) -> None:
    secret = "AIzaSyHardeningSecret9876543210XYZ"
    bearer = "Bearer super_secret_oauth_token_123456"
    settings = _settings(tmp_path, api_key=secret)
    logger = configure_logging(settings, log_filename="sec_redact.log", force_reconfigure=True)

    try:
        raise RuntimeError(f"Failed with {secret} and {bearer}")
    except RuntimeError:
        logger.exception("External call failed")

    for h in logger.handlers:
        h.flush()
    log_text = (tmp_path / "logs" / "sec_redact.log").read_text(encoding="utf-8")
    assert secret not in log_text
    assert "super_secret_oauth_token_123456" not in log_text
    assert "[REDACTED" in log_text

    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


# ---------------------------------------------------------------------------
# 4. Corrupt JSON, Corrupt SQLite, SQL Injection & Concurrent DB Access
# ---------------------------------------------------------------------------


def test_corrupt_json_recovery_and_corrupt_sqlite_handling(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    (tmp_path / "data" / "candidate_profiles").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "candidate_profiles" / "confirmed_candidate_profile.json").write_text(
        "{corrupt", encoding="utf-8"
    )
    assert load_confirmed_profile(settings=settings) is None

    (tmp_path / "data" / "discovered_jobs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "discovered_jobs" / "jobs.json").write_text("{corrupt", encoding="utf-8")
    assert load_discovered_jobs(settings=settings) == []

    (tmp_path / "data" / "match_results").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "match_results" / "matches.json").write_text("{corrupt", encoding="utf-8")
    assert load_match_results(settings=settings) is None

    (tmp_path / "data" / "generated_documents").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "generated_documents" / "latest_documents.json").write_text(
        "{corrupt", encoding="utf-8"
    )
    assert load_document_draft_record(settings=settings) is None

    (tmp_path / "data" / "approvals").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "approvals" / "latest_approval.json").write_text(
        "{corrupt", encoding="utf-8"
    )
    assert load_approval_record(settings=settings) is None

    (tmp_path / "data" / "workflows").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "workflows" / "latest_workflow.json").write_text(
        "{corrupt", encoding="utf-8"
    )
    with pytest.raises(WorkflowPersistenceError):
        load_workflow_state(settings=settings)

    # Corrupt SQLite file handled gracefully by UI without unhandled crash
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_text("NOT A SQLITE DATABASE FILE", encoding="utf-8")
    db = DatabaseManager(db_path=corrupt_db)
    with pytest.raises(sqlite3.DatabaseError):
        db.initialize()

    monkeypatch.setenv("DATABASE_PATH", str(corrupt_db))
    monkeypatch.setattr(
        "orchestrator.workflow.get_workflow_storage_dir",
        lambda settings=None: tmp_path / "data" / "workflows",
    )
    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=15)
    assert not app_test.exception
    assert any("SQLite database unavailable" in e.value for e in app_test.error)


def test_sql_injection_safety_and_concurrent_sqlite_updates(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    tracker = ApplicationTracker(settings=settings)
    cand = _cand()
    malicious_job = _job(jid="job-sqli-1").model_copy(
        update={
            "title": "Engineer'); DROP TABLE applications; --",
            "company": "Evil'; DELETE FROM candidates; --",
        }
    )

    app = tracker.create_or_get_application(candidate=cand, job=malicious_job)
    assert app.company == "Evil'; DELETE FROM candidates; --"

    # Concurrent status updates under WAL + busy_timeout
    def _worker(idx: int) -> None:
        tracker.update_application_status(
            app.application_id,
            ApplicationStatus.MANUAL_SUBMISSION_REQUIRED,
            changed_by=f"worker-{idx}",
            note=f"Note '; DROP TABLE application_status_history; -- #{idx}",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_worker, range(8)))

    history = tracker.get_status_history(app.application_id)
    # 1 initial SAVED + 8 concurrent updates = 9 history rows, tables intact
    assert len(history) == 9
    assert len(tracker.list_applications(cand.candidate_id)) == 1
