"""Deterministic, fact-grounded local fallback for transient Gemini 503/quota outages."""

from __future__ import annotations

import re
from pathlib import Path

from agents.document_generator import DocumentGenerationResult, _collect_missing_info_warnings
from agents.job_matcher import normalize_skill
from config.settings import Settings, load_settings
from schemas.application import ApprovalStatus, GeneratedDocuments
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
from services.approval_service import invalidate_approvals_for_job
from services.document_service import (
    CoverLetterDraft,
    DocumentDraftRecord,
    TailoredExperienceSection,
    TailoredProjectSection,
    TailoredResumeDraft,
    compute_candidate_fingerprint,
    compute_content_version,
    compute_job_fingerprint,
    get_generated_docs_storage_dir,
    render_cover_letter_docx,
    render_tailored_resume_docx,
    sanitize_filename_part,
    save_document_draft_record,
)
from services.job_sources import _KNOWN_SKILL_PATTERNS

_EMAIL_SEARCH_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_SEARCH_RE = re.compile(r"(?:\+?\d[\d\s\-()]{7,}\d)")
_YEARS_EXPLICIT_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:professional\s+|work\s+|software\s+|industry\s+)?experience\b",
    re.IGNORECASE,
)


def extract_profile_locally(
    *,
    resume_text: str,
    filename: str,
    target_role: str | None = None,
    preferred_location: str | None = None,
    reason: str = "Gemini AI is temporarily overloaded (503).",
) -> CandidateProfile:
    """Extract verifiable contact info and skills deterministically when Gemini is unavailable."""
    lines = [line.strip() for line in resume_text.splitlines() if line.strip()]

    email_m = _EMAIL_SEARCH_RE.search(resume_text)
    email = email_m.group(0) if email_m else None

    phone_m = _PHONE_SEARCH_RE.search(resume_text)
    phone = phone_m.group(0).strip() if phone_m else None

    # First clean line without URL/email/phone/section header looks like candidate name
    full_name: str | None = None
    skip_headers = {"resume", "curriculum vitae", "cv", "summary", "profile", "skills", "education", "experience"}
    for line in lines[:5]:
        low = line.lower()
        if low in skip_headers or "@" in line or "http" in low or len(line.split()) > 5:
            continue
        if any(ch.isdigit() for ch in line):
            continue
        full_name = line
        break

    technical_skills: list[str] = []
    seen: set[str] = set()
    for label, pattern in _KNOWN_SKILL_PATTERNS:
        if pattern.search(resume_text):
            low = label.lower()
            if low not in seen:
                seen.add(low)
                technical_skills.append(label)

    exp_years: float | None = None
    ym = _YEARS_EXPLICIT_RE.search(resume_text)
    if ym:
        val = float(ym.group(1))
        if 0.0 <= val <= 50.0:
            exp_years = val

    warnings = [
        f"{reason} Basic details and skills were extracted locally — please review, complete any missing sections, and confirm.",
    ]
    if not full_name:
        warnings.append("Please verify or enter your Full Name.")
    if not email and not phone:
        warnings.append("No email address or phone number detected.")

    return CandidateProfile(
        full_name=full_name,
        email=email,
        phone=phone,
        target_role=target_role.strip() if target_role and target_role.strip() else None,
        preferred_location=preferred_location.strip() if preferred_location and preferred_location.strip() else None,
        experience_years=exp_years,
        skills=list(technical_skills),
        technical_skills=technical_skills,
        soft_skills=[],
        source_resume_filename=Path(filename).name,
        extraction_warnings=warnings,
        is_verified=False,
        verified_at=None,
    )


def generate_documents_locally(
    candidate: CandidateProfile,
    job: JobPosting,
    *,
    reason: str = "Gemini AI was temporarily busy (503).",
    settings: Settings | None = None,
) -> DocumentGenerationResult:
    """Create a fact-grounded tailored resume and cover letter locally without fabricating facts."""
    active_settings = settings or load_settings()
    missing_warnings = _collect_missing_info_warnings(candidate, job)

    job_skill_norms = {normalize_skill(s) for s in [*job.required_skills, *job.preferred_skills] if s.strip()}
    prioritized: list[str] = []
    other_skills: list[str] = []
    seen_norms: set[str] = set()
    for skill in [*candidate.technical_skills, *candidate.skills]:
        norm = normalize_skill(skill)
        if not norm or norm in seen_norms:
            continue
        seen_norms.add(norm)
        if norm in job_skill_norms:
            prioritized.append(skill)
        else:
            other_skills.append(skill)
    ordered_skills = [*prioritized, *other_skills]

    role_label = candidate.target_role or job.title
    top_skills_text = ", ".join(ordered_skills[:6]) if ordered_skills else "software development"
    exp_text = (
        f" with {candidate.experience_years:g} years of experience"
        if candidate.experience_years is not None and candidate.experience_years > 0
        else ""
    )
    summary = (
        f"{role_label}{exp_text} skilled in {top_skills_text}. "
        f"Focused on contributing effectively to {job.title}"
        + (f" at {job.company}." if job.company else ".")
    )

    experience_sections = [
        TailoredExperienceSection(
            company=exp.company,
            title=exp.title,
            location=exp.location,
            start_date=exp.start_date,
            end_date=exp.end_date,
            is_current=exp.is_current,
            bullets=list(exp.responsibilities),
        )
        for exp in candidate.experience
    ]
    project_sections = [
        TailoredProjectSection(
            name=proj.name,
            technologies=list(proj.technologies),
            description=proj.description,
            url=proj.url,
        )
        for proj in candidate.projects
    ]

    resume_draft = TailoredResumeDraft(
        summary=summary,
        prioritized_skills=ordered_skills,
        experience_sections=experience_sections,
        project_sections=project_sections,
        suggested_wording_notes=[
            f"Local fact-grounded draft generated ({reason}).",
            "Reordered verified candidate skills to prioritize job-relevant skills first.",
        ],
    )

    company_name = job.company or "Hiring Team"
    matched_list = ", ".join(prioritized[:5]) if prioritized else top_skills_text
    paragraphs = [
        f"Dear {company_name} Hiring Team,",
        (
            f"I am writing to apply for the {job.title} position"
            + (f" at {job.company}" if job.company else "")
            + f". My verified background includes hands-on work with {matched_list}."
        ),
        (
            f"I am excited to bring these skills and my verified experience"
            + (f" ({candidate.projects[0].name})" if candidate.projects else "")
            + f" to the {job.title} role."
        ),
        f"Thank you for your time and consideration.\nSincerely,\n{candidate.full_name or 'Candidate'}",
    ]
    cover_draft = CoverLetterDraft(
        subject=f"Application for {job.title}" + (f" at {job.company}" if job.company else ""),
        paragraphs=paragraphs,
        full_text="\n\n".join(paragraphs),
    )

    cand_fp = compute_candidate_fingerprint(candidate)
    job_fp = compute_job_fingerprint(job)
    version = compute_content_version(cand_fp, job_fp, resume_draft, cover_draft.full_text)

    out_dir = get_generated_docs_storage_dir(active_settings)
    safe_job = sanitize_filename_part(job.job_id)
    resume_docx_path = render_tailored_resume_docx(
        candidate, resume_draft, out_dir / f"resume_{safe_job}_{version}.docx"
    )
    cover_docx_path = render_cover_letter_docx(
        candidate, job, cover_draft, out_dir / f"cover_letter_{safe_job}_{version}.docx"
    )

    docs = GeneratedDocuments(
        job_id=job.job_id,
        candidate_id=candidate.candidate_id,
        candidate_fingerprint=cand_fp,
        job_fingerprint=job_fp,
        cover_letter_path=str(cover_docx_path),
        tailored_resume_path=str(resume_docx_path),
        content_version=version,
        fact_check_warnings=[],
        missing_information_warnings=missing_warnings,
        approval_status=ApprovalStatus.PENDING,
        is_stale=False,
    )
    record = DocumentDraftRecord(
        documents=docs,
        resume_draft=resume_draft,
        cover_letter_draft=cover_draft,
        verified_facts_snapshot={
            "verified_skills": list(candidate.skills),
            "verified_employers": [f"{e.title} @ {e.company}" for e in candidate.experience],
            "verified_projects": [p.name for p in candidate.projects],
            "verified_education": [e.institution for e in candidate.education],
            "verified_certifications": list(candidate.certifications),
            "target_job": f"{job.title} @ {company_name}",
        },
    )
    save_document_draft_record(record, settings=active_settings)
    invalidate_approvals_for_job(
        job.job_id,
        "Documents regenerated; previous approval invalidated.",
        settings=active_settings,
    )

    return DocumentGenerationResult(
        success=True,
        record=record,
        fact_check_warnings=[],
        missing_information_warnings=missing_warnings,
    )
