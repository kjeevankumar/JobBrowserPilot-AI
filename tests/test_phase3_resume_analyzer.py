"""Phase 3 tests for ResumeAnalyzerAgent, fact grounding, error handling, corrections, and UI."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from google.genai import errors as genai_errors
from streamlit.testing.v1 import AppTest

from agents.resume_analyzer import (
    ResumeAnalyzerAgent,
    apply_candidate_corrections,
    load_confirmed_profile,
    save_confirmed_profile,
)
from config.settings import Settings, configure_logging
from schemas.candidate import CandidateProfile
from services.gemini_service import (
    GeminiAuthenticationError,
    GeminiQuotaError,
    GeminiService,
    GeminiTimeoutError,
)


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


def _test_settings(tmp_path: Path, *, api_key: str = "AIzaSyMockKey1234567890123456") -> Settings:
    return Settings(
        project_root=tmp_path,
        gemini_api_key=api_key,
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )


def _make_pdf(lines: list[str]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=11)
        y += 18
    raw = doc.tobytes()
    doc.close()
    return raw


def test_analyze_valid_resume_pdf_and_extract_structured_profile(tmp_path: Path) -> None:
    pdf_bytes = _make_pdf(
        [
            "Taylor Morgan",
            "taylor.morgan@example.com | +1-555-010-2020 | Austin, TX",
            "Summary: Backend developer with 3 years of experience building APIs.",
            "Technical Skills: Python, FastAPI, SQLite, Docker",
            "Soft Skills: Technical Writing, Collaboration",
            "Experience: Northstar Labs - Software Engineer (Jan 2022 - Jan 2025)",
            "Education: B.S. Computer Science, Lakeview University (2017 - 2021)",
            "Projects: Resume Screener - Built with Python and Streamlit",
            "Certifications: AWS Certified Cloud Practitioner",
            "Achievements: Winner, University Hackathon 2020",
        ]
    )
    payload = {
        "full_name": "Taylor Morgan",
        "email": "taylor.morgan@example.com",
        "phone": "+1-555-010-2020",
        "location": "Austin, TX",
        "technical_skills": ["Python", "FastAPI", "SQLite", "Docker"],
        "soft_skills": ["Technical Writing", "Collaboration"],
        "education": [
            {
                "institution": "Lakeview University",
                "degree": "B.S.",
                "field_of_study": "Computer Science",
                "start_date": "2017",
                "end_date": "2021",
            }
        ],
        "experience": [
            {
                "company": "Northstar Labs",
                "title": "Software Engineer",
                "start_date": "Jan 2022",
                "end_date": "Jan 2025",
                "is_current": False,
                "responsibilities": ["Built backend APIs"],
            }
        ],
        "projects": [
            {
                "name": "Resume Screener",
                "description": "Built with Python and Streamlit",
                "technologies": ["Python", "Streamlit"],
            }
        ],
        "certifications": ["AWS Certified Cloud Practitioner"],
        "achievements": ["Winner, University Hackathon 2020"],
        "experience_years": 3.0,
        "extraction_warnings": [],
    }
    mock_api = _MockModelsAPI(results=[SimpleNamespace(text=json.dumps(payload), parsed=None)])
    gemini = GeminiService(settings=_test_settings(tmp_path), client=_MockClient(mock_api))
    agent = ResumeAnalyzerAgent(gemini_service=gemini, settings=_test_settings(tmp_path))

    result = agent.analyze_resume_bytes(
        pdf_bytes,
        "taylor_resume.pdf",
        mime_type="application/pdf",
        target_role="Backend Engineer",
        preferred_location="Remote",
    )

    assert result.success is True
    assert result.profile is not None
    profile = result.profile
    assert profile.full_name == "Taylor Morgan"
    assert profile.email == "taylor.morgan@example.com"
    assert profile.experience_years == 3.0
    assert profile.technical_skills == ["Python", "FastAPI", "SQLite", "Docker"]
    assert profile.soft_skills == ["Technical Writing", "Collaboration"]
    assert "Python" in profile.skills and "Collaboration" in profile.skills
    assert profile.target_role == "Backend Engineer"
    assert profile.preferred_location == "Remote"
    assert profile.is_verified is False
    assert profile.verified_at is None


def test_analyze_missing_fields_preserves_nulls_and_adds_warnings(tmp_path: Path) -> None:
    resume_text = "Skills: Python, SQL\nProjects: CLI Budget Tool"
    payload = {
        "full_name": None,
        "email": None,
        "phone": None,
        "technical_skills": ["Python", "SQL"],
        "soft_skills": [],
        "education": [],
        "experience": [],
        "projects": [{"name": "CLI Budget Tool"}],
        "certifications": [],
        "achievements": [],
        "experience_years": None,
        "extraction_warnings": [],
    }
    mock_api = _MockModelsAPI(results=[SimpleNamespace(text=json.dumps(payload), parsed=None)])
    gemini = GeminiService(settings=_test_settings(tmp_path), client=_MockClient(mock_api))
    agent = ResumeAnalyzerAgent(gemini_service=gemini, settings=_test_settings(tmp_path))

    result = agent.analyze_resume_text(resume_text, "minimal.docx")

    assert result.success is True
    assert result.profile is not None
    assert result.profile.full_name is None
    assert result.profile.email is None
    assert result.profile.experience == []
    assert result.profile.experience_years is None
    joined_warnings = " ".join(result.profile.extraction_warnings).lower()
    assert "full name" in joined_warnings
    assert "email" in joined_warnings
    assert "experience" in joined_warnings


def test_ambiguous_experience_clears_inferred_years_and_flags_unverified_claims(
    tmp_path: Path,
) -> None:
    resume_text = (
        "Jordan Blake\n"
        "jordan@example.com\n"
        "Experience: Acme Co - Developer (approx 2022 - unknown)\n"
        "Skills: Python\n"
    )
    payload = {
        "full_name": "Jordan Blake",
        "email": "not-an-email",
        "technical_skills": ["Python", "Kubernetes"],  # Kubernetes is ungrounded
        "soft_skills": [],
        "education": [],
        "experience": [
            {
                "company": "Acme Co",
                "title": "Developer",
                "start_date": "approx 2022",
                "end_date": "unknown",
                "is_current": False,
            }
        ],
        "projects": [],
        "certifications": [],
        "achievements": [],
        "experience_years": 4.0,  # Should be cleared due to ambiguous dates
        "extraction_warnings": [],
    }
    mock_api = _MockModelsAPI(results=[SimpleNamespace(text=json.dumps(payload), parsed=None)])
    gemini = GeminiService(settings=_test_settings(tmp_path), client=_MockClient(mock_api))
    agent = ResumeAnalyzerAgent(gemini_service=gemini, settings=_test_settings(tmp_path))

    result = agent.analyze_resume_text(resume_text, "jordan.pdf")

    assert result.success is True
    assert result.profile is not None
    assert result.profile.experience_years is None
    assert result.profile.email is None
    joined = " ".join(result.profile.extraction_warnings).lower()
    assert "ambiguous" in joined
    assert "kubernetes" in joined
    assert "email" in joined


def test_invalid_and_empty_gemini_outputs_return_controlled_errors(tmp_path: Path) -> None:
    # Malformed output after retry
    bad_api = _MockModelsAPI(
        results=[
            SimpleNamespace(text="{broken", parsed=None),
            SimpleNamespace(text="{still-broken", parsed=None),
        ]
    )
    gemini_bad = GeminiService(settings=_test_settings(tmp_path), client=_MockClient(bad_api))
    agent_bad = ResumeAnalyzerAgent(gemini_service=gemini_bad, settings=_test_settings(tmp_path))

    res_bad = agent_bad.analyze_resume_text("Jane Doe\nPython developer", "jane.pdf")
    assert res_bad.success is False
    assert res_bad.error_type == "malformed_output"

    # Empty output across attempts
    empty_api = _MockModelsAPI(
        results=[
            SimpleNamespace(text="  ", parsed=None),
            SimpleNamespace(text="", parsed=None),
        ]
    )
    gemini_empty = GeminiService(settings=_test_settings(tmp_path), client=_MockClient(empty_api))
    agent_empty = ResumeAnalyzerAgent(gemini_service=gemini_empty, settings=_test_settings(tmp_path))

    res_empty = agent_empty.analyze_resume_text("Jane Doe\nPython developer", "jane.pdf")
    assert res_empty.success is False
    assert res_empty.error_type == "empty_response"


@pytest.mark.parametrize(
    ("api_key", "raised_error", "expected_type"),
    [
        ("", None, "missing_api_key"),
        ("AIzaSyBadKey1234567890123456", GeminiAuthenticationError("Invalid key"), "invalid_api_key"),
        ("AIzaSyMockKey1234567890123456", GeminiQuotaError("Quota exceeded"), "quota_exceeded"),
        ("AIzaSyMockKey1234567890123456", TimeoutError("Request timed out"), "timeout"),
        (
            "AIzaSyMockKey1234567890123456",
            genai_errors.ClientError(429, {"error": {"message": "Quota limit"}}),
            "quota_exceeded",
        ),
        (
            "AIzaSyMockKey1234567890123456",
            genai_errors.ClientError(401, {"error": {"message": "API key invalid"}}),
            "invalid_api_key",
        ),
    ],
)
def test_gemini_api_failures_handled_gracefully(
    tmp_path: Path,
    api_key: str,
    raised_error: Exception | None,
    expected_type: str,
) -> None:
    settings = _test_settings(tmp_path, api_key=api_key)
    client = _MockClient(_MockModelsAPI(error=raised_error)) if raised_error is not None else None
    gemini = GeminiService(settings=settings, client=client)
    agent = ResumeAnalyzerAgent(gemini_service=gemini, settings=settings)

    result = agent.analyze_resume_text("Sample resume text with Python skills", "cv.pdf")

    assert result.success is False
    assert result.profile is None
    assert result.error_type == expected_type
    assert result.error_message


def test_parse_failure_short_circuits_before_gemini(tmp_path: Path) -> None:
    mock_api = _MockModelsAPI(results=[SimpleNamespace(text="{}", parsed=None)])
    gemini = GeminiService(settings=_test_settings(tmp_path), client=_MockClient(mock_api))
    agent = ResumeAnalyzerAgent(gemini_service=gemini, settings=_test_settings(tmp_path))

    result = agent.analyze_resume_bytes(b"not-a-pdf", "broken.pdf")

    assert result.success is False
    assert result.error_type == "parse_corrupted_file"
    assert len(mock_api.calls) == 0


def test_candidate_corrections_confirmation_and_persistence(tmp_path: Path) -> None:
    extracted = CandidateProfile(
        full_name="Alex Rivera",
        email="alex@example.com",
        technical_skills=["Python"],
        soft_skills=[],
        source_resume_filename="alex.pdf",
        extraction_warnings=["Verify location"],
        is_verified=False,
    )

    with pytest.raises(ValueError):
        save_confirmed_profile(extracted, settings=_test_settings(tmp_path))

    confirmed = apply_candidate_corrections(
        extracted,
        {
            "location": "Chicago, IL",
            "target_role": "Data Engineer",
            "technical_skills": ["Python", "SQL"],
            "soft_skills": ["Communication"],
            "experience_years": 2.5,
        },
        confirm=True,
    )

    assert confirmed.candidate_id == extracted.candidate_id
    assert confirmed.source_resume_filename == "alex.pdf"
    assert confirmed.is_verified is True
    assert confirmed.verified_at is not None
    assert confirmed.skills == ["Python", "SQL", "Communication"]
    assert confirmed.experience_years == 2.5

    saved_path = save_confirmed_profile(confirmed, settings=_test_settings(tmp_path))
    assert saved_path.is_file()

    reloaded = load_confirmed_profile(settings=_test_settings(tmp_path))
    assert reloaded is not None
    assert reloaded.candidate_id == confirmed.candidate_id
    assert reloaded.is_verified is True
    assert reloaded.location == "Chicago, IL"
    assert reloaded.skills == ["Python", "SQL", "Communication"]


def test_resume_analyzer_never_logs_pii_or_secrets(tmp_path: Path) -> None:
    secret_key = "AIzaSySuperSecretKey9999999999999"
    pii_sentinel = "SECRET_CANDIDATE_NAME_XYZ"
    email_sentinel = "secret.person.xyz@example.com"
    settings = _test_settings(tmp_path, api_key=secret_key)
    logger = configure_logging(settings, log_filename="analyzer_privacy.log", force_reconfigure=True)
    logger.setLevel(logging.DEBUG)

    payload = {
        "full_name": pii_sentinel,
        "email": email_sentinel,
        "technical_skills": ["Python"],
        "soft_skills": [],
        "education": [],
        "experience": [],
        "projects": [],
        "certifications": [],
        "achievements": [],
        "experience_years": None,
        "extraction_warnings": [],
    }
    mock_api = _MockModelsAPI(results=[SimpleNamespace(text=json.dumps(payload), parsed=None)])
    gemini = GeminiService(settings=settings, client=_MockClient(mock_api))
    agent = ResumeAnalyzerAgent(gemini_service=gemini, settings=settings)

    res = agent.analyze_resume_text(f"{pii_sentinel}\n{email_sentinel}\nPython", "private.pdf")
    assert res.success is True

    for handler in logger.handlers:
        handler.flush()
    log_text = (tmp_path / "logs" / "analyzer_privacy.log").read_text(encoding="utf-8")
    assert secret_key not in log_text
    assert pii_sentinel not in log_text
    assert email_sentinel not in log_text

    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)


def test_streamlit_candidate_profile_review_and_confirm_flow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr(
        "agents.resume_analyzer.get_profile_storage_dir",
        lambda settings=None: tmp_path / "candidate_profiles",
    )

    # Pre-seed an extracted unverified profile in session state and verify review/confirm UI
    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.session_state["confirmed_candidate_profile"] = None
    app_test.session_state["active_candidate_profile"] = CandidateProfile(
        full_name="Samira Patel",
        email="samira@example.com",
        technical_skills=["Python"],
        soft_skills=["Teamwork"],
        source_resume_filename="samira.pdf",
        extraction_warnings=["Target role missing"],
        is_verified=False,
    )
    app_test.run(timeout=15)
    app_test.sidebar.radio[0].set_value("Candidate Profile").run(timeout=15)

    assert not app_test.exception
    assert app_test.header[0].value == "Candidate Profile"
    assert any("Extracted (Unverified)" in w.value for w in app_test.warning)

    # Edit Target Role inside the review form and submit confirmation
    target_role_inputs = [ti for ti in app_test.text_input if ti.label == "Target Role"]
    assert target_role_inputs
    target_role_inputs[0].set_value("Backend Engineer")
    confirm_buttons = [b for b in app_test.button if "Confirm" in b.label]
    assert confirm_buttons
    confirm_buttons[0].click().run(timeout=15)

    assert not app_test.exception
    confirmed = app_test.session_state["confirmed_candidate_profile"]
    assert confirmed.is_verified is True
    assert confirmed.target_role == "Backend Engineer"
    saved_file = tmp_path / "candidate_profiles" / "confirmed_candidate_profile.json"
    assert saved_file.is_file()
