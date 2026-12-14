"""Phase 2 tests for Pydantic v2 schemas and PDF/DOCX resume parsing."""

from __future__ import annotations

import io
import logging
import struct
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import docx
import pymupdf
import pytest
from pydantic import ValidationError

from config.settings import Settings, configure_logging
from schemas import (
    Application,
    ApplicationRecord,
    ApplicationStatus,
    ApprovalRecord,
    ApprovalStatus,
    CandidateProfile,
    EducationItem,
    ExperienceItem,
    GeneratedDocuments,
    Job,
    JobMatch,
    JobPosting,
    JobRequirements,
    JobSource,
    ProjectItem,
    WorkflowStage,
    WorkflowState,
)
from services.resume_parser import (
    ResumeParseStatus,
    parse_resume_bytes,
    parse_resume_file,
)


def _make_minimal_png_bytes(width: int = 8, height: int = 8) -> bytes:
    """Build a valid tiny RGBA PNG in memory for scanned-PDF tests."""
    raw_rows = b"".join(b"\x00" + (b"\x00\x00\x00\xff" * width) for _ in range(height))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


def _build_pdf_bytes(
    lines: list[str] | None = None,
    *,
    title: str | None = None,
    encrypt_password: str | None = None,
    embed_image: bool = False,
) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    if title:
        doc.set_metadata({"title": title})
    if lines:
        y = 72
        for line in lines:
            page.insert_text((72, y), line, fontsize=11)
            y += 18
    if embed_image:
        rect = pymupdf.Rect(72, 120, 220, 268)
        page.insert_image(rect, stream=_make_minimal_png_bytes())

    if encrypt_password:
        return doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=encrypt_password,
            owner_pw=encrypt_password + "_owner",
        )
    data = doc.tobytes()
    doc.close()
    return data


def _build_docx_bytes(
    paragraphs: list[str] | None = None,
    tables: list[list[list[str]]] | None = None,
    *,
    title: str | None = None,
) -> bytes:
    document = docx.Document()
    if title:
        document.core_properties.title = title
    for text in paragraphs or []:
        document.add_paragraph(text)
    for table_rows in tables or []:
        if not table_rows:
            continue
        table = document.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, cell_val in enumerate(row):
                table.cell(r_idx, c_idx).text = cell_val
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Schema tests
# ---------------------------------------------------------------------------


def test_candidate_profile_defaults_and_deduplication() -> None:
    profile = CandidateProfile(
        source_resume_filename="sample_resume.pdf",
        skills=["Python", "python", " SQL ", "FastAPI"],
        email="alex.rivera@example.com",
        education=[EducationItem(institution="State University", degree="B.S.")],
        experience=[ExperienceItem(company="Acme Corp", title="Backend Intern")],
        projects=[ProjectItem(name="Job Tracker", technologies=["Python", "SQLite", "python"])],
    )

    assert len(profile.candidate_id) >= 1
    assert profile.skills == ["Python", "SQL", "FastAPI"]
    assert profile.projects[0].technologies == ["Python", "SQLite"]
    assert profile.full_name is None
    assert profile.extraction_warnings == []


def test_candidate_profile_rejects_invalid_inputs() -> None:
    with pytest.raises(ValidationError):
        CandidateProfile(source_resume_filename="", email="alex@example.com")

    with pytest.raises(ValidationError):
        CandidateProfile(source_resume_filename="cv.pdf", email="not-an-email")

    with pytest.raises(ValidationError):
        CandidateProfile(source_resume_filename="cv.pdf", experience_years=-1.0)


def test_job_and_job_requirements_validation_and_aliases() -> None:
    assert Job is JobPosting

    reqs = JobRequirements(
        required_skills=["Python", "FastAPI", "python"],
        preferred_skills=["Docker"],
        experience_requirement="2+ years",
        min_years_experience=2.0,
    )
    job = Job(
        job_id="sample-001",
        title="Python Backend Engineer",
        description="Build reliable REST services and SQL pipelines.",
        requirements=reqs,
        job_url="https://example.com/jobs/1",
        source=JobSource.SAMPLE,
    )

    assert job.is_sample is True
    assert job.required_skills == ["Python", "FastAPI"]
    assert job.preferred_skills == ["Docker"]
    assert job.experience_requirement == "2+ years"

    with pytest.raises(ValidationError):
        Job(
            job_id="bad-url",
            title="Engineer",
            description="Role description",
            job_url="ftp://example.com/job",
            source=JobSource.MANUAL,
        )

    with pytest.raises(ValidationError):
        JobRequirements(min_years_experience=-2.0)


def test_job_match_bounds_and_defaults() -> None:
    match = JobMatch(
        candidate_id="cand-1",
        job_id="job-1",
        score=82.5,
        matched_skills=["Python", "SQL", "python"],
        missing_skills=["Kubernetes"],
        experience_fit="Meets 2+ years requirement",
        explanation="Strong backend overlap; missing Kubernetes.",
    )
    assert match.matched_skills == ["Python", "SQL"]
    assert match.location_fit == "Unknown"
    assert match.scoring_version == "1.0.0"

    with pytest.raises(ValidationError):
        JobMatch(
            candidate_id="cand-1",
            job_id="job-1",
            score=105.0,
            experience_fit="Good",
            explanation="Invalid high score",
        )


def test_application_approval_and_workflow_schemas() -> None:
    assert Application is ApplicationRecord

    docs = GeneratedDocuments(job_id="job-1", content_version="v1-sha256")
    assert docs.approval_status == ApprovalStatus.PENDING

    approval = ApprovalRecord(
        candidate_id="cand-1",
        job_id="job-1",
        content_version="v1-sha256",
    )
    assert approval.decision == ApprovalStatus.PENDING

    now = datetime.now(timezone.utc)
    app = Application(
        candidate_id="cand-1",
        job_id="job-1",
        approval_timestamp=now,
        submission_timestamp=now + timedelta(minutes=2),
    )
    assert app.status == ApplicationStatus.SAVED
    assert app.submission_method == "manual"

    with pytest.raises(ValidationError):
        Application(
            candidate_id="cand-1",
            job_id="job-1",
            created_at=now,
            updated_at=now - timedelta(minutes=1),
        )

    with pytest.raises(ValidationError):
        Application(
            candidate_id="cand-1",
            job_id="job-1",
            approval_timestamp=now,
            submission_timestamp=now - timedelta(seconds=5),
        )

    wf = WorkflowState(candidate_id="cand-1")
    assert wf.current_stage == WorkflowStage.COLLECT_INPUT
    assert wf.discovered_job_ids == []


# ---------------------------------------------------------------------------
# Resume parser tests
# ---------------------------------------------------------------------------


def test_parse_valid_pdf_extracts_text_and_metadata(tmp_path: Path) -> None:
    pdf_bytes = _build_pdf_bytes(
        lines=[
            "Jordan Taylor",
            "Software Engineer | jordan.taylor@example.com",
            "Skills: Python, FastAPI, PostgreSQL, Docker, pytest",
            "Experience: CloudSystems Inc - Backend Developer (2022 - 2025)",
        ],
        title="Jordan Taylor Resume",
    )
    pdf_path = tmp_path / "jordan_resume.pdf"
    pdf_path.write_bytes(pdf_bytes)

    result = parse_resume_file(pdf_path, mime_type="application/pdf")

    assert result.success is True
    assert result.status == ResumeParseStatus.SUCCESS
    assert "Jordan Taylor" in result.text
    assert "PostgreSQL" in result.text
    assert result.metadata.page_count == 1
    assert result.metadata.word_count >= 10
    assert result.metadata.document_title == "Jordan Taylor Resume"


def test_parse_valid_docx_extracts_paragraphs_tables_and_metadata(tmp_path: Path) -> None:
    docx_bytes = _build_docx_bytes(
        paragraphs=[
            "Morgan Lee",
            "Data Analyst | morgan.lee@example.com",
        ],
        tables=[
            [
                ["Skills", "Python, SQL, Pandas"],
                ["Education", "B.Sc. Computer Science, Metro Tech"],
            ]
        ],
        title="Morgan Lee CV",
    )
    docx_path = tmp_path / "morgan_cv.docx"
    docx_path.write_bytes(docx_bytes)

    result = parse_resume_file(
        docx_path,
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    assert result.success is True
    assert result.status == ResumeParseStatus.SUCCESS
    assert "Morgan Lee" in result.text
    assert "Pandas" in result.text
    assert "Metro Tech" in result.text
    assert result.metadata.paragraph_count == 2
    assert result.metadata.table_count == 1
    assert result.metadata.document_title == "Morgan Lee CV"


def test_parse_empty_documents() -> None:
    zero_pdf = parse_resume_bytes(b"", "empty.pdf")
    assert zero_pdf.success is False
    assert zero_pdf.status == ResumeParseStatus.EMPTY_DOCUMENT

    blank_pdf = parse_resume_bytes(_build_pdf_bytes(lines=[]), "blank_page.pdf")
    assert blank_pdf.success is False
    assert blank_pdf.status == ResumeParseStatus.EMPTY_DOCUMENT

    blank_docx = parse_resume_bytes(_build_docx_bytes(paragraphs=["   ", ""]), "blank.docx")
    assert blank_docx.success is False
    assert blank_docx.status == ResumeParseStatus.EMPTY_DOCUMENT


def test_parse_scanned_image_pdf_returns_ocr_required() -> None:
    scanned_pdf = _build_pdf_bytes(lines=[], embed_image=True)
    result = parse_resume_bytes(scanned_pdf, "scanned_resume.pdf")

    assert result.success is False
    assert result.status == ResumeParseStatus.OCR_REQUIRED
    assert result.metadata.has_images is True
    assert result.warnings
    assert "OCR" in result.warnings[0]


def test_parse_password_protected_pdf_and_docx() -> None:
    locked_pdf = _build_pdf_bytes(
        lines=["Protected Resume Content"],
        encrypt_password="secret123",
    )
    pdf_result = parse_resume_bytes(locked_pdf, "locked.pdf")
    assert pdf_result.success is False
    assert pdf_result.status == ResumeParseStatus.PASSWORD_PROTECTED

    fake_encrypted_docx = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1" + b"\x00" * 32 + b"EncryptedPackage"
    docx_result = parse_resume_bytes(fake_encrypted_docx, "locked.docx")
    assert docx_result.success is False
    assert docx_result.status == ResumeParseStatus.PASSWORD_PROTECTED


def test_parse_corrupted_files() -> None:
    corrupt_pdf = parse_resume_bytes(b"%PDF-1.4\nnot-a-valid-pdf-body", "corrupt.pdf")
    assert corrupt_pdf.success is False
    assert corrupt_pdf.status == ResumeParseStatus.CORRUPTED_FILE

    corrupt_docx = parse_resume_bytes(b"PK\x03\x04corrupted-zip-data", "corrupt.docx")
    assert corrupt_docx.success is False
    assert corrupt_docx.status == ResumeParseStatus.CORRUPTED_FILE


def test_parse_unsupported_formats_mime_mismatch_and_size_limit() -> None:
    txt_res = parse_resume_bytes(b"Plain text resume", "resume.txt")
    assert txt_res.success is False
    assert txt_res.status == ResumeParseStatus.UNSUPPORTED_FORMAT

    mime_mismatch = parse_resume_bytes(b"%PDF-1.4...", "resume.pdf", mime_type="image/png")
    assert mime_mismatch.success is False
    assert mime_mismatch.status == ResumeParseStatus.UNSUPPORTED_FORMAT

    oversized = parse_resume_bytes(b"x" * 2048, "big.pdf", max_bytes=1024)
    assert oversized.success is False
    assert oversized.status == ResumeParseStatus.FILE_TOO_LARGE


def test_resume_parser_never_logs_document_contents(tmp_path: Path) -> None:
    sentinel = "CONFIDENTIAL_RESUME_TEXT_998877"
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="",
        gemini_model="",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    logger = configure_logging(settings, log_filename="parser_privacy.log", force_reconfigure=True)
    logger.setLevel(logging.DEBUG)

    pdf_bytes = _build_pdf_bytes(
        lines=[
            sentinel,
            "Senior Python Developer with SQL and Playwright experience across multiple systems.",
        ]
    )
    result = parse_resume_bytes(pdf_bytes, "private_cv.pdf")
    assert result.success is True

    for handler in logger.handlers:
        handler.flush()
    log_text = (tmp_path / "logs" / "parser_privacy.log").read_text(encoding="utf-8")
    assert sentinel not in log_text

    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)
