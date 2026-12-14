"""Document formatting (DOCX), content versioning, invalidation, and metadata persistence."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from docx import Document
from docx.shared import Pt
from pydantic import BaseModel, Field, ValidationError

from config.settings import (
    Settings,
    atomic_write_text,
    ensure_contained_path,
    load_settings,
)
from schemas.application import ApprovalStatus, GeneratedDocuments
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting

logger = logging.getLogger("browserpilot.document_service")


class TailoredExperienceSection(BaseModel):
    """Experience item preserving verified facts alongside tailored bullet phrasing."""

    company: str
    title: str
    location: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    is_current: bool = False
    bullets: list[str] = Field(default_factory=list)


class TailoredProjectSection(BaseModel):
    """Project item preserving verified name and technologies."""

    name: str
    technologies: list[str] = Field(default_factory=list)
    description: str | None = None
    url: str | None = None


class TailoredResumeDraft(BaseModel):
    """ATS-friendly structured resume draft distinguishing verified facts and suggested wording."""

    summary: str = ""
    prioritized_skills: list[str] = Field(default_factory=list)
    experience_sections: list[TailoredExperienceSection] = Field(default_factory=list)
    project_sections: list[TailoredProjectSection] = Field(default_factory=list)
    suggested_wording_notes: list[str] = Field(default_factory=list)


class CoverLetterDraft(BaseModel):
    """Job-specific cover letter draft."""

    subject: str = ""
    paragraphs: list[str] = Field(default_factory=list)
    full_text: str = ""


class DocumentDraftRecord(BaseModel):
    """Persisted metadata + editable draft text without duplicating CandidateProfile."""

    documents: GeneratedDocuments
    resume_draft: TailoredResumeDraft
    cover_letter_draft: CoverLetterDraft
    verified_facts_snapshot: dict[str, list[str] | str | None] = Field(default_factory=dict)


def sanitize_filename_part(value: str, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip()).strip("_")
    return (cleaned[:max_len] or "document").lower()


def compute_candidate_fingerprint(candidate: CandidateProfile) -> str:
    """Compute a deterministic hash of verified candidate facts."""
    payload = {
        "candidate_id": candidate.candidate_id,
        "full_name": candidate.full_name,
        "email": candidate.email,
        "phone": candidate.phone,
        "location": candidate.location,
        "target_role": candidate.target_role,
        "experience_years": candidate.experience_years,
        "skills": candidate.skills,
        "technical_skills": candidate.technical_skills,
        "soft_skills": candidate.soft_skills,
        "education": [e.model_dump() for e in candidate.education],
        "experience": [e.model_dump() for e in candidate.experience],
        "projects": [p.model_dump() for p in candidate.projects],
        "certifications": candidate.certifications,
        "achievements": candidate.achievements,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_job_fingerprint(job: JobPosting) -> str:
    """Compute a deterministic hash of selected job posting fields."""
    payload = {
        "job_id": job.job_id,
        "title": job.title,
        "company": job.company,
        "location": job.location,
        "description": job.description,
        "required_skills": job.required_skills,
        "preferred_skills": job.preferred_skills,
        "experience_requirement": job.experience_requirement,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_content_version(
    candidate_fp: str,
    job_fp: str,
    resume_draft: TailoredResumeDraft,
    cover_letter_text: str,
) -> str:
    """Compute a unique version hash bound to candidate, job, and document content."""
    payload = {
        "candidate_fp": candidate_fp,
        "job_fp": job_fp,
        "resume": resume_draft.model_dump(),
        "cover_letter": cover_letter_text.strip(),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return f"v-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


def check_document_validity(
    docs: GeneratedDocuments,
    candidate: CandidateProfile,
    job: JobPosting,
) -> tuple[bool, str | None]:
    """Check whether generated documents still match the current candidate and job."""
    if docs.candidate_id and docs.candidate_id != candidate.candidate_id:
        return False, "Candidate profile changed (different candidate_id)."
    if docs.job_id != job.job_id:
        return False, "Selected job changed (different job_id)."

    current_cand_fp = compute_candidate_fingerprint(candidate)
    if docs.candidate_fingerprint and docs.candidate_fingerprint != current_cand_fp:
        return False, "Candidate profile details changed after documents were generated."

    current_job_fp = compute_job_fingerprint(job)
    if docs.job_fingerprint and docs.job_fingerprint != current_job_fp:
        return False, "Selected job posting details changed after documents were generated."

    return True, None


def invalidate_if_stale(
    docs: GeneratedDocuments,
    candidate: CandidateProfile,
    job: JobPosting,
    *,
    approval_storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> GeneratedDocuments:
    """Mark documents stale and reset approval if candidate or job changed."""
    is_valid, reason = check_document_validity(docs, candidate, job)
    if is_valid:
        return docs
    if approval_storage_dir is not None or settings is not None:
        from services.approval_service import invalidate_approvals_for_job

        invalidate_approvals_for_job(
            docs.job_id,
            reason or "Documents became stale due to candidate or job update.",
            content_version=docs.content_version,
            storage_dir=approval_storage_dir,
            settings=settings,
        )
    return docs.model_copy(
        update={
            "is_stale": True,
            "stale_reason": reason,
            "approval_status": ApprovalStatus.PENDING,
            "updated_at": datetime.now(timezone.utc),
        }
    )


def render_tailored_resume_docx(
    candidate: CandidateProfile,
    resume_draft: TailoredResumeDraft,
    output_path: Path,
) -> Path:
    """Render an ATS-friendly single-column DOCX resume preserving verified candidate facts."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)

    name_heading = doc.add_heading(candidate.full_name or "Candidate", level=0)
    name_heading.paragraph_format.space_after = Pt(2)

    contact_parts = [p for p in [candidate.email, candidate.phone, candidate.location] if p]
    if contact_parts:
        p = doc.add_paragraph(" | ".join(contact_parts))
        p.paragraph_format.space_after = Pt(8)

    if resume_draft.summary.strip():
        doc.add_heading("Professional Summary", level=1)
        doc.add_paragraph(resume_draft.summary.strip())

    skills_to_render = resume_draft.prioritized_skills or candidate.skills
    if skills_to_render:
        doc.add_heading("Skills", level=1)
        doc.add_paragraph(", ".join(skills_to_render))

    if resume_draft.experience_sections:
        doc.add_heading("Experience", level=1)
        for exp in resume_draft.experience_sections:
            end_label = "Present" if exp.is_current else (exp.end_date or "")
            date_span = " – ".join(p for p in [exp.start_date or "", end_label] if p)
            loc_suffix = f" | {exp.location}" if exp.location else ""
            header_line = f"{exp.title} — {exp.company}{loc_suffix}"
            if date_span:
                header_line += f" ({date_span})"
            role_p = doc.add_paragraph()
            run = role_p.add_run(header_line)
            run.bold = True
            for bullet in exp.bullets:
                doc.add_paragraph(bullet, style="List Bullet")

    if resume_draft.project_sections:
        doc.add_heading("Projects", level=1)
        for proj in resume_draft.project_sections:
            tech_suffix = f" [{', '.join(proj.technologies)}]" if proj.technologies else ""
            proj_p = doc.add_paragraph()
            run = proj_p.add_run(f"{proj.name}{tech_suffix}")
            run.bold = True
            if proj.description:
                doc.add_paragraph(proj.description)

    if candidate.education:
        doc.add_heading("Education", level=1)
        for edu in candidate.education:
            degree_part = " ".join(p for p in [edu.degree, edu.field_of_study] if p)
            dates = " – ".join(p for p in [edu.start_date or "", edu.end_date or ""] if p)
            line = f"{edu.institution}"
            if degree_part:
                line = f"{degree_part}, {line}"
            if dates:
                line += f" ({dates})"
            doc.add_paragraph(line)

    if candidate.certifications:
        doc.add_heading("Certifications", level=1)
        for cert in candidate.certifications:
            doc.add_paragraph(cert, style="List Bullet")

    if candidate.achievements:
        doc.add_heading("Achievements", level=1)
        for ach in candidate.achievements:
            doc.add_paragraph(ach, style="List Bullet")

    doc.save(str(output_path))
    return output_path


def render_cover_letter_docx(
    candidate: CandidateProfile,
    job: JobPosting,
    cover_letter: CoverLetterDraft,
    output_path: Path,
) -> Path:
    """Render a clean DOCX cover letter referencing verified candidate contact details."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(11)

    if candidate.full_name:
        p = doc.add_paragraph()
        run = p.add_run(candidate.full_name)
        run.bold = True
    contact_parts = [p for p in [candidate.email, candidate.phone, candidate.location] if p]
    if contact_parts:
        doc.add_paragraph(" | ".join(contact_parts))

    doc.add_paragraph("")
    company_label = job.company or "Hiring Team"
    doc.add_paragraph(f"Re: {job.title} — {company_label}")
    doc.add_paragraph("")

    body = cover_letter.full_text.strip() or "\n\n".join(cover_letter.paragraphs)
    for block in body.split("\n\n"):
        cleaned = block.strip()
        if cleaned:
            doc.add_paragraph(cleaned)

    doc.save(str(output_path))
    return output_path


def get_generated_docs_storage_dir(settings: Settings | None = None) -> Path:
    active = settings or load_settings()
    out_dir = active.generated_documents_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def get_docs_metadata_dir(settings: Settings | None = None) -> Path:
    active = settings or load_settings()
    meta_dir = active.project_root / "data" / "generated_documents"
    meta_dir.mkdir(parents=True, exist_ok=True)
    return meta_dir


def is_safe_generated_doc_path(
    raw_path: str | None,
    allowed_dir: Path | None = None,
) -> bool:
    """Verify a document path points to an existing .docx file within allowed_dir (if given)."""
    if not raw_path or not raw_path.strip():
        return False
    target = Path(raw_path)
    if target.suffix.lower() != ".docx":
        return False
    if allowed_dir is not None:
        try:
            ensure_contained_path(allowed_dir, target)
        except ValueError:
            return False
    return target.is_file()


def save_document_draft_record(
    record: DocumentDraftRecord,
    metadata_dir: Path | None = None,
    settings: Settings | None = None,
) -> Path:
    """Persist generated document metadata & draft text without duplicating CandidateProfile."""
    target_dir = metadata_dir or get_docs_metadata_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)

    safe_job = sanitize_filename_part(record.documents.job_id, max_len=50)
    out_path = ensure_contained_path(target_dir, target_dir / f"{safe_job}_docs.json")
    payload = record.model_dump_json(indent=2)
    atomic_write_text(out_path, payload)

    latest_path = ensure_contained_path(target_dir, target_dir / "latest_documents.json")
    atomic_write_text(latest_path, payload)
    logger.info(
        "Saved document metadata for job='%s' version='%s'.",
        record.documents.job_id,
        record.documents.content_version,
    )
    return out_path


def load_document_draft_record(
    job_id: str | None = None,
    metadata_dir: Path | None = None,
    settings: Settings | None = None,
) -> DocumentDraftRecord | None:
    """Load persisted document metadata & draft text for a job or latest generated set."""
    target_dir = metadata_dir or get_docs_metadata_dir(settings)
    if job_id:
        safe_job = sanitize_filename_part(job_id, max_len=50)
        in_path = target_dir / f"{safe_job}_docs.json"
    else:
        in_path = target_dir / "latest_documents.json"
    if not in_path.is_file():
        return None
    try:
        return DocumentDraftRecord.model_validate_json(in_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ValidationError):
        logger.warning("Failed to parse document metadata JSON; returning None.")
        return None


def apply_document_edits(
    record: DocumentDraftRecord,
    candidate: CandidateProfile,
    job: JobPosting,
    *,
    new_resume_summary: str,
    new_cover_letter_text: str,
    docs_dir: Path | None = None,
    metadata_dir: Path | None = None,
    approval_storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> DocumentDraftRecord:
    """Apply user edits, re-render DOCX files, create a new version, and invalidate approval."""
    updated_resume = record.resume_draft.model_copy(
        update={"summary": new_resume_summary.strip()}
    )
    paragraphs = [p.strip() for p in new_cover_letter_text.split("\n\n") if p.strip()]
    updated_cover = record.cover_letter_draft.model_copy(
        update={
            "paragraphs": paragraphs,
            "full_text": new_cover_letter_text.strip(),
        }
    )

    cand_fp = compute_candidate_fingerprint(candidate)
    job_fp = compute_job_fingerprint(job)
    new_version = compute_content_version(
        cand_fp, job_fp, updated_resume, updated_cover.full_text
    )

    out_dir = docs_dir or get_generated_docs_storage_dir(settings)
    safe_job = sanitize_filename_part(job.job_id)
    resume_docx = render_tailored_resume_docx(
        candidate,
        updated_resume,
        out_dir / f"resume_{safe_job}_{new_version}.docx",
    )
    cover_docx = render_cover_letter_docx(
        candidate,
        job,
        updated_cover,
        out_dir / f"cover_letter_{safe_job}_{new_version}.docx",
    )

    updated_docs = record.documents.model_copy(
        update={
            "candidate_id": candidate.candidate_id,
            "candidate_fingerprint": cand_fp,
            "job_fingerprint": job_fp,
            "tailored_resume_path": str(resume_docx),
            "cover_letter_path": str(cover_docx),
            "content_version": new_version,
            "approval_status": ApprovalStatus.PENDING,
            "is_stale": False,
            "stale_reason": None,
            "updated_at": datetime.now(timezone.utc),
        }
    )
    updated_record = record.model_copy(
        update={
            "documents": updated_docs,
            "resume_draft": updated_resume,
            "cover_letter_draft": updated_cover,
        }
    )
    save_document_draft_record(updated_record, metadata_dir=metadata_dir, settings=settings)
    if updated_docs.content_version != record.documents.content_version:
        from services.approval_service import invalidate_approvals_for_job

        invalidate_approvals_for_job(
            job.job_id,
            "Document content edited; new version requires fresh approval.",
            content_version=record.documents.content_version,
            storage_dir=approval_storage_dir,
            settings=settings,
        )
    return updated_record
