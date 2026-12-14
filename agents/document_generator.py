"""Document Generation Agent: fact-grounded tailored resume and cover letter creation."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agents.job_matcher import _supported_experience_years, normalize_skill
from config.settings import Settings, load_settings
from schemas.application import ApprovalStatus, GeneratedDocuments
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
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
from services.gemini_service import (
    GeminiAuthenticationError,
    GeminiConfigurationError,
    GeminiQuotaError,
    GeminiResponseError,
    GeminiService,
    GeminiServiceError,
    GeminiTimeoutError,
    GeminiUnavailableError,
    create_gemini_service,
)
from services.job_sources import _KNOWN_SKILL_PATTERNS

logger = logging.getLogger("browserpilot.document_generator")

_CL_YEARS_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:[a-z]+\s+){0,3}experience\b",
    re.IGNORECASE,
)

_DOC_GEN_SYSTEM_PROMPT = """You are an ethical, strictly fact-grounded career document assistant.
Your task is to draft an ATS-friendly tailored resume adaptation and a concise job-specific cover letter
using ONLY the verified facts provided in the candidate profile.

STRICT RULES:
1. NEVER invent skills, employers, job titles, dates, degrees, projects, certifications, metrics, or years of experience.
2. You may reorder existing candidate skills and refine phrasing of existing responsibilities/projects to align with the job's terminology, ONLY when factually accurate.
3. Reference the actual target company and job title in the cover letter.
4. Do NOT claim experience or skills the candidate does not possess. If requirements are missing from the candidate profile, list them in `missing_information_notes` rather than claiming them.
5. Clearly list what wording was adapted/reordered in `suggested_wording_notes`."""


class _TailoredExpDraft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    company: str
    title: str
    bullets: list[str] = Field(default_factory=list)


class _TailoredProjDraft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str
    description: str | None = None


class _GeminiDocumentPayload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    tailored_summary: str = ""
    prioritized_skills: list[str] = Field(default_factory=list)
    tailored_experience: list[_TailoredExpDraft] = Field(default_factory=list)
    tailored_projects: list[_TailoredProjDraft] = Field(default_factory=list)
    cover_letter_subject: str = ""
    cover_letter_paragraphs: list[str] = Field(default_factory=list)
    suggested_wording_notes: list[str] = Field(default_factory=list)
    missing_information_notes: list[str] = Field(default_factory=list)


class DocumentGenerationResult(BaseModel):
    """Structured result returned by `DocumentGenerationAgent`."""

    success: bool
    record: DocumentDraftRecord | None = None
    fact_check_warnings: list[str] = Field(default_factory=list)
    missing_information_warnings: list[str] = Field(default_factory=list)
    error_type: str | None = None
    error_message: str | None = None


def _map_gemini_error(exc: GeminiServiceError) -> tuple[str, str]:
    if isinstance(exc, GeminiConfigurationError):
        msg = str(exc)
        err_type = "missing_api_key" if "GEMINI_API_KEY" in msg else "configuration_error"
        return err_type, msg
    if isinstance(exc, GeminiAuthenticationError):
        return "invalid_api_key", str(exc)
    if isinstance(exc, GeminiQuotaError):
        return "quota_exceeded", str(exc)
    if isinstance(exc, GeminiUnavailableError):
        return "service_unavailable", str(exc)
    if isinstance(exc, GeminiTimeoutError):
        return "timeout", str(exc)
    if isinstance(exc, GeminiResponseError):
        msg = str(exc)
        err_type = "empty_response" if "empty" in msg.lower() else "malformed_output"
        return err_type, msg
    return "gemini_error", str(exc)


def _collect_missing_info_warnings(
    candidate: CandidateProfile,
    job: JobPosting,
) -> list[str]:
    warnings: list[str] = []
    if not candidate.email:
        warnings.append("Candidate email is missing from profile; omitted from documents.")
    if not candidate.phone:
        warnings.append("Candidate phone number is missing from profile; omitted from documents.")
    if not candidate.experience:
        warnings.append("Candidate profile has no work experience entries; resume omits Experience section.")
    if not candidate.education:
        warnings.append("Candidate profile has no education entries; resume omits Education section.")
    if not candidate.skills:
        warnings.append("Candidate profile lists no skills.")
    if not job.company:
        warnings.append("Selected job posting does not specify a company name; cover letter uses generic hiring team salutation.")
    if not job.required_skills:
        warnings.append("Selected job posting does not list structured required skills.")
    return warnings


def _candidate_verified_skill_norms(candidate: CandidateProfile) -> set[str]:
    raw_skills = [
        *candidate.skills,
        *candidate.technical_skills,
        *candidate.soft_skills,
    ]
    for proj in candidate.projects:
        raw_skills.extend(proj.technologies)
    return {normalize_skill(s) for s in raw_skills if s and s.strip()}


def _candidate_searchable_corpus(candidate: CandidateProfile) -> str:
    parts: list[str] = [
        *candidate.skills,
        *candidate.technical_skills,
        *candidate.soft_skills,
        *candidate.certifications,
        *candidate.achievements,
    ]
    for exp in candidate.experience:
        parts.extend([exp.company, exp.title, *exp.responsibilities])
    for proj in candidate.projects:
        parts.extend([proj.name, proj.description or "", *proj.technologies])
    return " ".join(parts).lower()


class DocumentGenerationAgent:
    """Generates fact-grounded tailored resumes and cover letters via Gemini + python-docx."""

    def __init__(
        self,
        gemini_service: GeminiService | None = None,
        settings: Settings | None = None,
        docs_dir: Path | None = None,
        metadata_dir: Path | None = None,
    ) -> None:
        self._settings = settings or load_settings()
        self._gemini = gemini_service or create_gemini_service(self._settings)
        self._docs_dir = docs_dir
        self._metadata_dir = metadata_dir

    def generate_documents(
        self,
        candidate: CandidateProfile | None,
        job: JobPosting | None,
        *,
        strict_grounding: bool = False,
    ) -> DocumentGenerationResult:
        """Generate, validate, version, and persist a tailored resume and cover letter."""
        if candidate is None or not candidate.candidate_id:
            return DocumentGenerationResult(
                success=False,
                error_type="missing_candidate_profile",
                error_message="A verified candidate profile is required before generating documents.",
            )
        if not candidate.is_verified:
            return DocumentGenerationResult(
                success=False,
                error_type="unverified_candidate_profile",
                error_message="Candidate profile must be reviewed and verified before generating documents.",
            )
        if job is None or not job.job_id or not job.title:
            return DocumentGenerationResult(
                success=False,
                error_type="missing_selected_job",
                error_message="An explicitly selected job posting is required to generate documents.",
            )

        missing_warnings = _collect_missing_info_warnings(candidate, job)
        prompt = self._build_prompt(candidate, job)

        logger.info(
            "Generating documents for candidate='%s' job='%s'.",
            candidate.candidate_id,
            job.job_id,
        )

        try:
            payload = self._gemini.generate_structured(
                prompt=prompt,
                response_model=_GeminiDocumentPayload,
                system_instruction=_DOC_GEN_SYSTEM_PROMPT,
                temperature=0.2,
            )
        except GeminiServiceError as exc:
            err_type, err_msg = _map_gemini_error(exc)
            logger.warning("Document generation Gemini failure (%s) for job='%s'.", err_type, job.job_id)
            return DocumentGenerationResult(
                success=False,
                missing_information_warnings=missing_warnings,
                error_type=err_type,
                error_message=err_msg,
            )
        except ValidationError as exc:
            return DocumentGenerationResult(
                success=False,
                missing_information_warnings=missing_warnings,
                error_type="malformed_output",
                error_message=f"Generated document payload failed validation: {exc}",
            )

        if not payload.cover_letter_paragraphs and not payload.tailored_summary:
            return DocumentGenerationResult(
                success=False,
                missing_information_warnings=missing_warnings,
                error_type="empty_response",
                error_message="Gemini returned empty document content.",
            )
        if not payload.cover_letter_paragraphs:
            return DocumentGenerationResult(
                success=False,
                missing_information_warnings=missing_warnings,
                error_type="empty_response",
                error_message="Gemini returned no cover letter paragraphs.",
            )

        resume_draft, cover_draft, fact_warnings, extra_missing = self._ground_and_build_drafts(
            candidate=candidate,
            job=job,
            payload=payload,
        )
        all_missing = list(dict.fromkeys([*missing_warnings, *extra_missing]))

        if strict_grounding and fact_warnings:
            return DocumentGenerationResult(
                success=False,
                fact_check_warnings=fact_warnings,
                missing_information_warnings=all_missing,
                error_type="fact_grounding_violation",
                error_message="Generated content violated strict fact-grounding rules.",
            )

        cand_fp = compute_candidate_fingerprint(candidate)
        job_fp = compute_job_fingerprint(job)
        version = compute_content_version(cand_fp, job_fp, resume_draft, cover_draft.full_text)

        out_dir = self._docs_dir or get_generated_docs_storage_dir(self._settings)
        safe_job = sanitize_filename_part(job.job_id)
        resume_docx_path = render_tailored_resume_docx(
            candidate,
            resume_draft,
            out_dir / f"resume_{safe_job}_{version}.docx",
        )
        cover_docx_path = render_cover_letter_docx(
            candidate,
            job,
            cover_draft,
            out_dir / f"cover_letter_{safe_job}_{version}.docx",
        )

        docs = GeneratedDocuments(
            job_id=job.job_id,
            candidate_id=candidate.candidate_id,
            candidate_fingerprint=cand_fp,
            job_fingerprint=job_fp,
            cover_letter_path=str(cover_docx_path),
            tailored_resume_path=str(resume_docx_path),
            content_version=version,
            fact_check_warnings=fact_warnings,
            missing_information_warnings=all_missing,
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
                "target_job": f"{job.title} @ {job.company or 'Hiring Team'}",
            },
        )
        save_document_draft_record(
            record,
            metadata_dir=self._metadata_dir,
            settings=self._settings,
        )
        from services.approval_service import invalidate_approvals_for_job

        invalidate_approvals_for_job(
            job.job_id,
            "Documents regenerated; previous approval invalidated.",
            settings=self._settings,
        )

        logger.info(
            "Generated documents for job='%s' version='%s' (fact_warnings=%d).",
            job.job_id,
            version,
            len(fact_warnings),
        )
        return DocumentGenerationResult(
            success=True,
            record=record,
            fact_check_warnings=fact_warnings,
            missing_information_warnings=all_missing,
        )

    def _build_prompt(self, candidate: CandidateProfile, job: JobPosting) -> str:
        cand_facts = {
            "full_name": candidate.full_name,
            "target_role": candidate.target_role,
            "experience_years": candidate.experience_years,
            "skills": candidate.skills,
            "experience": [e.model_dump() for e in candidate.experience],
            "projects": [p.model_dump() for p in candidate.projects],
            "education": [e.model_dump() for e in candidate.education],
            "certifications": candidate.certifications,
            "achievements": candidate.achievements,
        }
        job_facts = {
            "job_id": job.job_id,
            "title": job.title,
            "company": job.company,
            "location": job.location,
            "required_skills": job.required_skills,
            "preferred_skills": job.preferred_skills,
            "experience_requirement": job.experience_requirement,
            "description_excerpt": job.description[:2500],
        }
        return (
            "Generate a tailored ATS-friendly resume adaptation and a concise job-specific cover letter.\n"
            "Use ONLY verified candidate facts below; never invent skills, employers, dates, metrics, or experience.\n\n"
            f"VERIFIED CANDIDATE FACTS:\n{cand_facts}\n\n"
            f"SELECTED JOB POSTING:\n{job_facts}\n"
        )

    def _ground_and_build_drafts(
        self,
        *,
        candidate: CandidateProfile,
        job: JobPosting,
        payload: _GeminiDocumentPayload,
    ) -> tuple[TailoredResumeDraft, CoverLetterDraft, list[str], list[str]]:
        fact_warnings: list[str] = []
        extra_missing: list[str] = list(payload.missing_information_notes)

        # 1. Ground prioritized skills strictly against candidate skills
        verified_norms = _candidate_verified_skill_norms(candidate)
        grounded_skills: list[str] = []
        seen_norms: set[str] = set()
        for skill in payload.prioritized_skills:
            norm = normalize_skill(skill)
            if norm in verified_norms:
                if norm not in seen_norms:
                    seen_norms.add(norm)
                    grounded_skills.append(skill)
            else:
                fact_warnings.append(
                    f"Removed ungrounded skill '{skill}' from tailored resume (not in verified candidate profile)."
                )
        for cand_skill in candidate.skills:
            norm = normalize_skill(cand_skill)
            if norm not in seen_norms:
                seen_norms.add(norm)
                grounded_skills.append(cand_skill)

        # 2. Ground experience strictly against candidate.experience (preserve company/title/dates)
        draft_exp_by_key: dict[tuple[str, str], list[str]] = {}
        known_exp_keys = {
            (exp.company.strip().lower(), exp.title.strip().lower())
            for exp in candidate.experience
        }
        for item in payload.tailored_experience:
            key = (item.company.strip().lower(), item.title.strip().lower())
            if key not in known_exp_keys:
                fact_warnings.append(
                    f"Ignored ungrounded experience entry '{item.title} @ {item.company}' returned by generator."
                )
                continue
            if item.bullets:
                draft_exp_by_key[key] = [b.strip() for b in item.bullets if b.strip()]

        grounded_experience: list[TailoredExperienceSection] = []
        for exp in candidate.experience:
            key = (exp.company.strip().lower(), exp.title.strip().lower())
            bullets = draft_exp_by_key.get(key) or list(exp.responsibilities)
            grounded_experience.append(
                TailoredExperienceSection(
                    company=exp.company,
                    title=exp.title,
                    location=exp.location,
                    start_date=exp.start_date,
                    end_date=exp.end_date,
                    is_current=exp.is_current,
                    bullets=bullets,
                )
            )

        # 3. Ground projects strictly against candidate.projects
        draft_proj_by_name: dict[str, str] = {}
        known_proj_names = {p.name.strip().lower() for p in candidate.projects}
        for proj_draft in payload.tailored_projects:
            pkey = proj_draft.name.strip().lower()
            if pkey not in known_proj_names:
                fact_warnings.append(
                    f"Ignored ungrounded project '{proj_draft.name}' returned by generator."
                )
                continue
            if proj_draft.description:
                draft_proj_by_name[pkey] = proj_draft.description.strip()

        grounded_projects: list[TailoredProjectSection] = []
        for proj in candidate.projects:
            pkey = proj.name.strip().lower()
            grounded_projects.append(
                TailoredProjectSection(
                    name=proj.name,
                    technologies=list(proj.technologies),
                    description=draft_proj_by_name.get(pkey) or proj.description,
                    url=proj.url,
                )
            )

        resume_draft = TailoredResumeDraft(
            summary=payload.tailored_summary.strip(),
            prioritized_skills=grounded_skills,
            experience_sections=grounded_experience,
            project_sections=grounded_projects,
            suggested_wording_notes=list(payload.suggested_wording_notes),
        )

        # 4. Validate cover letter grounding
        paragraphs = [p.strip() for p in payload.cover_letter_paragraphs if p.strip()]
        cover_text = "\n\n".join(paragraphs)
        cover_lower = cover_text.lower()

        if job.title.lower() not in cover_lower:
            fact_warnings.append(
                f"Cover letter does not explicitly reference target job title '{job.title}'."
            )
        if job.company and job.company.lower() not in cover_lower:
            fact_warnings.append(
                f"Cover letter does not explicitly reference target company '{job.company}'."
            )

        # Check for ungrounded skills mentioned in cover letter
        cand_corpus = _candidate_searchable_corpus(candidate)
        skills_to_check: list[tuple[str, re.Pattern[str]]] = list(_KNOWN_SKILL_PATTERNS)
        for req_skill in [*job.required_skills, *job.preferred_skills]:
            if req_skill.strip():
                skills_to_check.append(
                    (req_skill.strip(), re.compile(rf"\b{re.escape(req_skill.strip())}\b", re.I))
                )

        checked_norms: set[str] = set()
        for label, pattern in skills_to_check:
            norm = normalize_skill(label)
            if norm in checked_norms:
                continue
            checked_norms.add(norm)
            if pattern.search(cover_text):
                if norm not in verified_norms and label.lower() not in cand_corpus:
                    fact_warnings.append(
                        f"Cover letter mentions skill '{label}', which is not in verified candidate profile."
                    )

        # Check for unsupported years-of-experience claims in cover letter
        supported_years = _supported_experience_years(candidate)
        for match in _CL_YEARS_RE.finditer(cover_text):
            claimed_years = float(match.group(1))
            if supported_years is None:
                fact_warnings.append(
                    f"Cover letter claims '{match.group(0)}', but candidate experience years are unconfirmed."
                )
            elif claimed_years > supported_years + 0.5:
                fact_warnings.append(
                    f"Cover letter claims '{match.group(0)}', exceeding supported candidate experience ({supported_years:g} yrs)."
                )

        # Check summary text for unsupported years-of-experience claims too
        for match in _CL_YEARS_RE.finditer(resume_draft.summary):
            claimed_years = float(match.group(1))
            if supported_years is None or claimed_years > supported_years + 0.5:
                fact_warnings.append(
                    f"Tailored resume summary claims '{match.group(0)}', not supported by verified experience."
                )

        subject = payload.cover_letter_subject.strip() or (
            f"Application for {job.title}" + (f" at {job.company}" if job.company else "")
        )
        cover_draft = CoverLetterDraft(
            subject=subject,
            paragraphs=paragraphs,
            full_text=cover_text,
        )

        return resume_draft, cover_draft, list(dict.fromkeys(fact_warnings)), extra_missing
