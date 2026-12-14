"""Phase 7 tests for DocumentGenerationAgent, document_service, grounding, versioning, and UI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import docx
import pytest
from google.genai import errors as genai_errors
from streamlit.testing.v1 import AppTest

from agents.document_generator import DocumentGenerationAgent
from config.settings import Settings
from schemas.application import ApprovalStatus
from schemas.candidate import CandidateProfile, EducationItem, ExperienceItem, ProjectItem
from schemas.job import JobPosting, JobSource
from services.document_service import (
    apply_document_edits,
    check_document_validity,
    invalidate_if_stale,
    load_document_draft_record,
)
from services.gemini_service import GeminiQuotaError, GeminiService


class _MockModelsAPI:
    def __init__(self, results=None, error: Exception | None = None) -> None:
        self._results = list(results or [])
        self._error = error
        self.calls: list[dict] = []

    def get(self, model: str):
        return SimpleNamespace(name=model)

    def generate_content(self, model: str, contents: str, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if self._error is not None:
            raise self._error
        if not self._results:
            return SimpleNamespace(text="", parsed=None)
        nxt = self._results.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class _MockClient:
    def __init__(self, models_api: _MockModelsAPI) -> None:
        self.models = models_api


def _test_settings(tmp_path: Path, api_key: str = "AIzaSyMockKey1234567890123456") -> Settings:
    return Settings(
        project_root=tmp_path,
        gemini_api_key=api_key,
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )


def _verified_candidate(**overrides) -> CandidateProfile:
    base = dict(
        candidate_id="cand-doc-1",
        full_name="Alex Rivera",
        email="alex.rivera@example.com",
        phone="+1-555-010-2020",
        location="Austin, TX",
        target_role="Backend Python Engineer",
        experience_years=3.0,
        technical_skills=["Python", "FastAPI", "PostgreSQL", "Docker"],
        soft_skills=["Technical Writing"],
        education=[
            EducationItem(
                institution="State University",
                degree="B.S.",
                field_of_study="Computer Science",
                start_date="2017",
                end_date="2021",
            )
        ],
        experience=[
            ExperienceItem(
                company="Northstar Labs",
                title="Software Engineer",
                start_date="Jan 2022",
                end_date="Jan 2025",
                responsibilities=["Built FastAPI microservices and PostgreSQL schemas."],
            )
        ],
        projects=[
            ProjectItem(
                name="API Gateway Monitor",
                description="Built health checks in Python and Docker.",
                technologies=["Python", "Docker"],
            )
        ],
        certifications=["AWS Certified Cloud Practitioner"],
        source_resume_filename="alex.pdf",
        is_verified=True,
    )
    base.update(overrides)
    return CandidateProfile(**base)


def _selected_job(**overrides) -> JobPosting:
    base = dict(
        job_id="greenhouse:cloudco:101",
        title="Backend Python Engineer",
        company="CloudCo",
        location="Remote",
        description="Build reliable microservices with Python, FastAPI, PostgreSQL, and Docker.",
        required_skills=["Python", "FastAPI", "PostgreSQL"],
        preferred_skills=["Docker"],
        experience_requirement="2+ years",
        job_url="https://boards.greenhouse.io/cloudco/jobs/101",
        source=JobSource.GREENHOUSE,
    )
    base.update(overrides)
    return JobPosting(**base)


def _valid_gemini_payload() -> dict:
    return {
        "tailored_summary": "Software Engineer with 3 years of experience building Python, FastAPI, and PostgreSQL backend services.",
        "prioritized_skills": ["Python", "FastAPI", "PostgreSQL", "Docker"],
        "tailored_experience": [
            {
                "company": "Northstar Labs",
                "title": "Software Engineer",
                "bullets": ["Designed and maintained FastAPI services backed by PostgreSQL."],
            }
        ],
        "tailored_projects": [
            {
                "name": "API Gateway Monitor",
                "description": "Implemented automated service health checks using Python and Docker.",
            }
        ],
        "cover_letter_subject": "Application for Backend Python Engineer at CloudCo",
        "cover_letter_paragraphs": [
            "Dear CloudCo Hiring Team,",
            "I am excited to apply for the Backend Python Engineer role at CloudCo. At Northstar Labs, I built FastAPI microservices and PostgreSQL schemas over 3 years of experience.",
            "Additionally, my API Gateway Monitor project demonstrates practical Python and Docker automation skills aligned with your stack.",
            "Thank you for your consideration.\nSincerely,\nAlex Rivera",
        ],
        "suggested_wording_notes": [
            "Prioritized Python, FastAPI, and PostgreSQL at the top of Skills.",
            "Aligned Northstar Labs bullet wording with CloudCo microservice terminology.",
        ],
        "missing_information_notes": [],
    }


def test_successful_resume_and_cover_letter_generation(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    mock_api = _MockModelsAPI(
        results=[SimpleNamespace(text=json.dumps(_valid_gemini_payload()), parsed=None)]
    )
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api)),
        settings=settings,
    )
    cand = _verified_candidate()
    job = _selected_job()

    result = agent.generate_documents(cand, job)

    assert result.success is True
    assert result.record is not None
    docs = result.record.documents
    assert docs.approval_status == ApprovalStatus.PENDING
    assert docs.content_version.startswith("v-")
    assert docs.fact_check_warnings == []

    # Verify DOCX files exist and contain preserved candidate & job facts
    resume_path = Path(docs.tailored_resume_path or "")
    cover_path = Path(docs.cover_letter_path or "")
    assert resume_path.is_file()
    assert cover_path.is_file()

    resume_doc = docx.Document(str(resume_path))
    resume_text = "\n".join(p.text for p in resume_doc.paragraphs)
    assert "Alex Rivera" in resume_text
    assert "Northstar Labs" in resume_text
    assert "State University" in resume_text
    assert "AWS Certified Cloud Practitioner" in resume_text

    cover_doc = docx.Document(str(cover_path))
    cover_text = "\n".join(p.text for p in cover_doc.paragraphs)
    assert "CloudCo" in cover_text
    assert "Backend Python Engineer" in cover_text

    # Persistence does not duplicate full CandidateProfile raw sections
    meta_path = tmp_path / "data" / "generated_documents" / "latest_documents.json"
    assert meta_path.is_file()
    reloaded = load_document_draft_record(job_id=job.job_id, settings=settings)
    assert reloaded is not None
    assert reloaded.documents.content_version == docs.content_version
    assert "verified_skills" in reloaded.verified_facts_snapshot


def test_missing_candidate_info_reported_without_fabrication(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    payload = _valid_gemini_payload()
    payload["tailored_summary"] = "Python developer focused on backend APIs."
    payload["tailored_experience"] = []
    payload["cover_letter_paragraphs"] = [
        "Dear Hiring Team,",
        "I am applying for the Backend Python Engineer position. My API Gateway Monitor project uses Python and Docker.",
    ]
    mock_api = _MockModelsAPI(results=[SimpleNamespace(text=json.dumps(payload), parsed=None)])
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api)),
        settings=settings,
    )

    sparse_cand = _verified_candidate(
        email=None,
        phone=None,
        experience=[],
        education=[],
        experience_years=None,
    )
    sparse_job = _selected_job(company=None, required_skills=[])

    result = agent.generate_documents(sparse_cand, sparse_job)

    assert result.success is True
    joined_missing = " ".join(result.missing_information_warnings).lower()
    assert "email" in joined_missing
    assert "phone" in joined_missing
    assert "work experience" in joined_missing
    assert "company name" in joined_missing


def test_unverified_candidate_and_missing_job_rejected(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    mock_api = _MockModelsAPI()
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api)),
        settings=settings,
    )

    res_missing_cand = agent.generate_documents(None, _selected_job())
    assert res_missing_cand.success is False
    assert res_missing_cand.error_type == "missing_candidate_profile"

    unverified = _verified_candidate(is_verified=False)
    res_unverified = agent.generate_documents(unverified, _selected_job())
    assert res_unverified.success is False
    assert res_unverified.error_type == "unverified_candidate_profile"

    res_missing_job = agent.generate_documents(_verified_candidate(), None)
    assert res_missing_job.success is False
    assert res_missing_job.error_type == "missing_selected_job"
    assert len(mock_api.calls) == 0


def test_gemini_failures_malformed_timeout_and_quota(tmp_path: Path) -> None:
    cand = _verified_candidate()
    job = _selected_job()

    # Malformed output after retry
    settings = _test_settings(tmp_path)
    malformed_api = _MockModelsAPI(
        results=[
            SimpleNamespace(text="{bad-json", parsed=None),
            SimpleNamespace(text="{still-bad", parsed=None),
        ]
    )
    agent_mal = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(malformed_api)),
        settings=settings,
    )
    res_mal = agent_mal.generate_documents(cand, job)
    assert res_mal.success is False
    assert res_mal.error_type == "malformed_output"

    # Empty cover letter paragraphs
    empty_payload = _valid_gemini_payload()
    empty_payload["cover_letter_paragraphs"] = []
    empty_api = _MockModelsAPI(results=[SimpleNamespace(text=json.dumps(empty_payload), parsed=None)])
    agent_empty = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(empty_api)),
        settings=settings,
    )
    res_empty = agent_empty.generate_documents(cand, job)
    assert res_empty.success is False
    assert res_empty.error_type == "empty_response"

    # Timeout
    timeout_api = _MockModelsAPI(error=TimeoutError("Timed out"))
    agent_to = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(timeout_api)),
        settings=settings,
    )
    res_to = agent_to.generate_documents(cand, job)
    assert res_to.success is False
    assert res_to.error_type == "timeout"

    # Quota exceeded (429)
    quota_api = _MockModelsAPI(error=GeminiQuotaError("Quota limit exceeded"))
    agent_q = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(quota_api)),
        settings=settings,
    )
    res_q = agent_q.generate_documents(cand, job)
    assert res_q.success is False
    assert res_q.error_type == "quota_exceeded"

    # APIError 429
    api_err_429 = _MockModelsAPI(
        error=genai_errors.ClientError(429, {"error": {"message": "Resource exhausted"}})
    )
    agent_429 = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(api_err_429)),
        settings=settings,
    )
    res_429 = agent_429.generate_documents(cand, job)
    assert res_429.success is False
    assert res_429.error_type == "quota_exceeded"


def test_fact_grounding_violations_stripped_and_flagged(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    hallucinated = _valid_gemini_payload()
    hallucinated["prioritized_skills"] = ["Python", "Kubernetes"]  # Kubernetes NOT in candidate profile
    hallucinated["tailored_experience"].append(
        {"company": "InventedCorp", "title": "Principal Architect", "bullets": ["Led 50 engineers"]}
    )
    hallucinated["tailored_projects"].append(
        {"name": "Fake AI Engine", "description": "Built imaginary platform"}
    )
    hallucinated["cover_letter_paragraphs"] = [
        "Dear CloudCo Hiring Team,",
        "With 10 years of experience in Kubernetes and Python, I am excited to apply for Backend Python Engineer at CloudCo.",
    ]

    mock_api = _MockModelsAPI(results=[SimpleNamespace(text=json.dumps(hallucinated), parsed=None)])
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api)),
        settings=settings,
    )
    cand = _verified_candidate()
    job = _selected_job(required_skills=["Python", "Kubernetes"])

    res = agent.generate_documents(cand, job)
    assert res.success is True
    assert res.record is not None
    # Invented items must NOT survive into tailored resume sections
    assert "Kubernetes" not in res.record.resume_draft.prioritized_skills
    assert all(e.company != "InventedCorp" for e in res.record.resume_draft.experience_sections)
    assert all(p.name != "Fake AI Engine" for p in res.record.resume_draft.project_sections)

    joined_warnings = " ".join(res.fact_check_warnings).lower()
    assert "kubernetes" in joined_warnings
    assert "inventedcorp" in joined_warnings
    assert "fake ai engine" in joined_warnings
    assert "10 years" in joined_warnings

    # Strict grounding mode rejects hallucinated drafts outright
    mock_api_strict = _MockModelsAPI(
        results=[SimpleNamespace(text=json.dumps(hallucinated), parsed=None)]
    )
    strict_agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api_strict)),
        settings=settings,
    )
    strict_res = strict_agent.generate_documents(cand, job, strict_grounding=True)
    assert strict_res.success is False
    assert strict_res.error_type == "fact_grounding_violation"


def test_document_version_changes_and_edits_invalidate_approval(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    mock_api = _MockModelsAPI(
        results=[SimpleNamespace(text=json.dumps(_valid_gemini_payload()), parsed=None)]
    )
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api)),
        settings=settings,
    )
    cand = _verified_candidate()
    job = _selected_job()

    res = agent.generate_documents(cand, job)
    assert res.success is True
    record = res.record
    assert record is not None
    v1 = record.documents.content_version

    # Simulate an existing approval before editing
    approved_record = record.model_copy(
        update={
            "documents": record.documents.model_copy(
                update={"approval_status": ApprovalStatus.APPROVED}
            )
        }
    )

    edited_record = apply_document_edits(
        approved_record,
        cand,
        job,
        new_resume_summary="Updated concise summary highlighting Python and FastAPI.",
        new_cover_letter_text="Dear CloudCo Hiring Team,\n\nUpdated tailored cover letter for Backend Python Engineer.",
        settings=settings,
    )

    assert edited_record.documents.content_version != v1
    assert edited_record.documents.approval_status == ApprovalStatus.PENDING
    assert Path(edited_record.documents.cover_letter_path or "").is_file()


def test_candidate_or_job_changes_invalidate_existing_documents(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    mock_api = _MockModelsAPI(
        results=[SimpleNamespace(text=json.dumps(_valid_gemini_payload()), parsed=None)]
    )
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api)),
        settings=settings,
    )
    cand = _verified_candidate()
    job = _selected_job()

    res = agent.generate_documents(cand, job)
    assert res.record is not None
    approved_docs = res.record.documents.model_copy(
        update={"approval_status": ApprovalStatus.APPROVED}
    )

    valid_now, _ = check_document_validity(approved_docs, cand, job)
    assert valid_now is True

    # Candidate profile skill updated -> invalidates old document
    modified_cand = _verified_candidate(technical_skills=["Python", "FastAPI", "PostgreSQL", "Docker", "Go"])
    cand_invalidated = invalidate_if_stale(approved_docs, modified_cand, job)
    assert cand_invalidated.is_stale is True
    assert cand_invalidated.approval_status == ApprovalStatus.PENDING
    assert "Candidate profile" in (cand_invalidated.stale_reason or "")

    # Selected job updated -> invalidates old document
    modified_job = _selected_job(title="Staff Python Engineer")
    job_invalidated = invalidate_if_stale(approved_docs, cand, modified_job)
    assert job_invalidated.is_stale is True
    assert job_invalidated.approval_status == ApprovalStatus.PENDING
    assert "Selected job" in (job_invalidated.stale_reason or "")


def test_streamlit_documents_preview_and_edit_flow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GEMINI_MODEL", "")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data" / "browserpilot.db"))
    monkeypatch.setattr(
        "agents.resume_analyzer.get_profile_storage_dir",
        lambda settings=None: tmp_path / "candidate_profiles",
    )
    monkeypatch.setattr(
        "agents.job_research.get_jobs_storage_dir",
        lambda settings=None: tmp_path / "discovered_jobs",
    )
    monkeypatch.setattr(
        "services.document_service.get_generated_docs_storage_dir",
        lambda settings=None: tmp_path / "generated_docx",
    )
    monkeypatch.setattr(
        "services.document_service.get_docs_metadata_dir",
        lambda settings=None: tmp_path / "docs_meta",
    )
    monkeypatch.setattr(
        "services.approval_service.get_approvals_storage_dir",
        lambda settings=None: tmp_path / "approvals",
    )
    monkeypatch.setattr(
        "orchestrator.workflow.get_workflow_storage_dir",
        lambda settings=None: tmp_path / "workflows",
    )

    settings = _test_settings(tmp_path)
    cand = _verified_candidate()
    job = _selected_job()

    # Pre-generate a draft with mocked Gemini so we can verify UI preview + edit versioning
    mock_api = _MockModelsAPI(
        results=[SimpleNamespace(text=json.dumps(_valid_gemini_payload()), parsed=None)]
    )
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(mock_api)),
        settings=settings,
        docs_dir=tmp_path / "generated_docx",
        metadata_dir=tmp_path / "docs_meta",
    )
    gen_res = agent.generate_documents(cand, job)
    assert gen_res.record is not None
    original_version = gen_res.record.documents.content_version

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.session_state["confirmed_candidate_profile"] = cand
    app_test.session_state["discovered_jobs"] = [job]
    app_test.session_state[f"doc_draft_{job.job_id}"] = gen_res.record
    app_test.run(timeout=15)

    app_test.sidebar.radio[0].set_value("Documents & Approval").run(timeout=15)
    assert not app_test.exception
    assert app_test.header[0].value == "Documents & Approval"

    # Edit cover letter body and save -> creates new version and keeps status PENDING
    cover_areas = [ta for ta in app_test.text_area if ta.label == "Cover Letter Body"]
    assert cover_areas
    cover_areas[0].set_value("Dear CloudCo Hiring Team,\n\nEdited cover letter for Backend Python Engineer.")
    save_buttons = [b for b in app_test.button if "Save Edits" in b.label]
    assert save_buttons
    save_buttons[0].click().run(timeout=15)

    assert not app_test.exception
    updated = app_test.session_state[f"doc_draft_{job.job_id}"]
    assert updated.documents.content_version != original_version
    assert updated.documents.approval_status == ApprovalStatus.PENDING
