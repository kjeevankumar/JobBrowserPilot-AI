"""Resume Analyzer Agent: Gemini-powered, fact-grounded candidate profile extraction."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from config.settings import (
    Settings,
    atomic_write_text,
    ensure_contained_path,
    load_settings,
)
from schemas.candidate import (
    CandidateProfile,
    EducationItem,
    ExperienceItem,
    ProjectItem,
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
from services.resume_parser import (
    MAX_RESUME_BYTES,
    ResumeParseResult,
    parse_resume_bytes,
    parse_resume_file,
)

logger = logging.getLogger("browserpilot.resume_analyzer")

_AMBIGUOUS_DATE_MARKERS = {
    "approx",
    "approximately",
    "unknown",
    "n/a",
    "na",
    "various",
    "recent",
    "recently",
    "tbd",
    "several",
    "unclear",
    "?",
    "~",
}
_EXPLICIT_YEARS_RE = re.compile(
    r"\b\d+(?:\.\d+)?\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:professional\s+|work\s+|software\s+|industry\s+)?experience\b"
    r"|\bexperience\s*[:\-]\s*\d+(?:\.\d+)?\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_RESUME_EXTRACTION_SYSTEM_PROMPT = """You are a strict, fact-only resume information extractor.
Extract ONLY facts that are explicitly stated in the provided resume text.

CRITICAL RULES:
1. NEVER invent, infer, embellish, or extrapolate skills, employers, job titles, dates, degrees, projects, certifications, metrics, or achievements.
2. If a field is not explicitly present in the resume text, return null (for single values) or [] (for lists).
3. Separate explicitly stated skills into `technical_skills` and `soft_skills` without adding unlisted skills.
4. Set `experience_years` ONLY when total years of experience are explicitly stated OR unambiguously calculable from complete start/end dates across roles. If dates are missing, partial, ambiguous, or unclear, set `experience_years` to null and add a brief explanation in `extraction_warnings`.
5. Include warnings in `extraction_warnings` whenever contact info, dates, or sections are incomplete or ambiguous."""


class _GeminiResumeExtraction(BaseModel):
    """Internal Gemini structured-output schema for resume facts."""

    model_config = ConfigDict(str_strip_whitespace=True)

    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    technical_skills: list[str] = Field(default_factory=list)
    soft_skills: list[str] = Field(default_factory=list)
    education: list[EducationItem] = Field(default_factory=list)
    experience: list[ExperienceItem] = Field(default_factory=list)
    projects: list[ProjectItem] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    achievements: list[str] = Field(default_factory=list)
    experience_years: float | None = None
    extraction_warnings: list[str] = Field(default_factory=list)


class ResumeAnalysisResult(BaseModel):
    """Result returned by `ResumeAnalyzerAgent`."""

    success: bool
    profile: CandidateProfile | None = None
    parse_result: ResumeParseResult | None = None
    warnings: list[str] = Field(default_factory=list)
    error_message: str | None = None
    error_type: str | None = None


_PLACEHOLDER_LOCATIONS = {
    "location",
    "preferred location",
    "city",
    "anywhere",
    "all",
    "any",
    "unspecified",
    "n/a",
    "na",
    "none",
    "null",
}


def _clean_location_value(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in _PLACEHOLDER_LOCATIONS:
        return None
    return cleaned


def _normalize_for_match(text: str) -> str:
    return " ".join(text.lower().split())


def _normalize_loose(text: str) -> str:
    return " ".join(re.sub(r"[-_/’'`\.]+", " ", text.lower()).split())


def _text_contains_fact(fact: str, normalized_source: str, loose_source: str) -> bool:
    norm_fact = _normalize_for_match(fact)
    if norm_fact and norm_fact in normalized_source:
        return True
    loose_fact = _normalize_loose(fact)
    return bool(loose_fact and loose_fact in loose_source)


def _is_date_ambiguous(date_str: str | None) -> bool:
    if not date_str or not date_str.strip():
        return True
    lowered = date_str.strip().lower()
    if any(marker in lowered for marker in _AMBIGUOUS_DATE_MARKERS):
        return True
    if not re.search(r"\b(?:19|20)\d{2}\b", lowered):
        return True
    return False


def _has_ambiguous_experience_dates(items: list[ExperienceItem]) -> bool:
    for item in items:
        if _is_date_ambiguous(item.start_date):
            return True
        if not item.is_current and _is_date_ambiguous(item.end_date):
            return True
    return False


def _dedupe_warnings(warnings: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in warnings:
        cleaned = item.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            result.append(cleaned)
    return result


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


class ResumeAnalyzerAgent:
    """Extracts a fact-grounded `CandidateProfile` from parsed resume text."""

    def __init__(
        self,
        gemini_service: GeminiService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or load_settings()
        self._gemini = gemini_service or create_gemini_service(self._settings)

    def _build_validated_profile(
        self,
        extracted: _GeminiResumeExtraction,
        resume_text: str,
        filename: str,
        target_role: str | None = None,
        preferred_location: str | None = None,
    ) -> CandidateProfile:
        warnings = list(extracted.extraction_warnings)
        normalized_source = _normalize_for_match(resume_text)

        email = extracted.email.strip() if extracted.email else None
        if email and not _EMAIL_RE.match(email):
            warnings.append(
                "Extracted email address did not match a valid format and was cleared for review."
            )
            email = None

        if not extracted.full_name:
            warnings.append("Candidate full name was not found in the resume.")
        if not email and not extracted.phone:
            warnings.append("No email address or phone number was found in the resume.")
        if not extracted.technical_skills and not extracted.soft_skills:
            warnings.append("No explicit skills were extracted from the resume.")
        if not extracted.experience:
            warnings.append("No work experience or internships were extracted.")
        if not extracted.education:
            warnings.append("No education history was extracted.")

        exp_years = extracted.experience_years
        has_explicit_years = bool(_EXPLICIT_YEARS_RE.search(resume_text))
        ambiguous_dates = _has_ambiguous_experience_dates(extracted.experience)

        if extracted.experience and ambiguous_dates:
            warnings.append(
                "Some experience entries have missing or ambiguous dates; verify dates before confirming."
            )

        if exp_years is not None:
            if exp_years < 0.0 or exp_years > 70.0:
                warnings.append(
                    "Extracted experience duration was out of valid bounds and cleared for review."
                )
                exp_years = None
            elif not extracted.experience and not has_explicit_years:
                warnings.append(
                    "Experience duration was cleared because no supporting experience entries or explicit duration were found."
                )
                exp_years = None
            elif ambiguous_dates and not has_explicit_years:
                warnings.append(
                    "Experience duration could not be verified from ambiguous or incomplete dates and was left blank."
                )
                exp_years = None

        # Grounding verification against source resume text (flags potential hallucinations)
        loose_source = _normalize_loose(resume_text)
        for company in [item.company for item in extracted.experience]:
            if not _text_contains_fact(company, normalized_source, loose_source):
                warnings.append(
                    f"Please verify extracted employer '{company}' — not matched verbatim in resume text."
                )
        for institution in [item.institution for item in extracted.education]:
            if not _text_contains_fact(institution, normalized_source, loose_source):
                warnings.append(
                    f"Please verify extracted institution '{institution}' — not matched verbatim in resume text."
                )
        for skill in [*extracted.technical_skills, *extracted.soft_skills]:
            if not _text_contains_fact(skill, normalized_source, loose_source):
                warnings.append(
                    f"Please verify extracted skill '{skill}' — not matched verbatim in resume text."
                )

        all_skills = [*extracted.technical_skills, *extracted.soft_skills]

        return CandidateProfile(
            full_name=extracted.full_name,
            email=email,
            phone=extracted.phone,
            location=_clean_location_value(extracted.location),
            target_role=target_role.strip() if target_role and target_role.strip() else None,
            preferred_location=_clean_location_value(preferred_location),
            experience_years=exp_years,
            skills=all_skills,
            technical_skills=extracted.technical_skills,
            soft_skills=extracted.soft_skills,
            education=extracted.education,
            experience=extracted.experience,
            projects=extracted.projects,
            certifications=extracted.certifications,
            achievements=extracted.achievements,
            source_resume_filename=filename,
            extraction_warnings=_dedupe_warnings(warnings),
            is_verified=False,
            verified_at=None,
        )

    def analyze_resume_text(
        self,
        resume_text: str,
        filename: str,
        target_role: str | None = None,
        preferred_location: str | None = None,
    ) -> ResumeAnalysisResult:
        """Analyze pre-extracted resume text into an unverified `CandidateProfile`."""
        cleaned_text = (resume_text or "").strip()
        if not cleaned_text:
            return ResumeAnalysisResult(
                success=False,
                error_type="empty_text",
                error_message="Cannot analyze an empty resume text payload.",
            )

        logger.info(
            "Starting Gemini resume analysis for '%s' (chars=%d).",
            Path(filename).name,
            len(cleaned_text),
        )
        prompt = (
            f"Resume filename: {Path(filename).name}\n\n"
            "Extract structured candidate facts from the resume text below.\n"
            "Remember: extract ONLY explicit facts, never invent or infer missing details, "
            "and leave `experience_years` null if dates are missing or ambiguous.\n\n"
            f"--- RESUME TEXT START ---\n{cleaned_text}\n--- RESUME TEXT END ---"
        )

        try:
            extracted = self._gemini.generate_structured(
                prompt=prompt,
                response_model=_GeminiResumeExtraction,
                system_instruction=_RESUME_EXTRACTION_SYSTEM_PROMPT,
                temperature=0.0,
            )
        except GeminiServiceError as exc:
            err_type, err_msg = _map_gemini_error(exc)
            logger.warning("Resume analysis failed (%s) for '%s'.", err_type, Path(filename).name)
            return ResumeAnalysisResult(
                success=False,
                error_type=err_type,
                error_message=err_msg,
            )
        except ValidationError as exc:
            logger.warning("Resume extraction validation failed for '%s'.", Path(filename).name)
            return ResumeAnalysisResult(
                success=False,
                error_type="validation_error",
                error_message=f"Extracted profile failed validation: {exc}",
            )

        try:
            profile = self._build_validated_profile(
                extracted=extracted,
                resume_text=cleaned_text,
                filename=Path(filename).name,
                target_role=target_role,
                preferred_location=preferred_location,
            )
        except ValidationError as exc:
            logger.warning("CandidateProfile validation failed for '%s'.", Path(filename).name)
            return ResumeAnalysisResult(
                success=False,
                error_type="validation_error",
                error_message=f"CandidateProfile validation error: {exc}",
            )

        logger.info(
            "Completed resume analysis for '%s' (warnings=%d).",
            profile.source_resume_filename,
            len(profile.extraction_warnings),
        )
        return ResumeAnalysisResult(
            success=True,
            profile=profile,
            warnings=list(profile.extraction_warnings),
        )

    def analyze_resume_bytes(
        self,
        file_bytes: bytes,
        filename: str,
        mime_type: str | None = None,
        target_role: str | None = None,
        preferred_location: str | None = None,
        max_bytes: int = MAX_RESUME_BYTES,
    ) -> ResumeAnalysisResult:
        """Parse uploaded resume bytes and run structured Gemini extraction."""
        parse_result = parse_resume_bytes(
            file_bytes=file_bytes,
            filename=filename,
            mime_type=mime_type,
            max_bytes=max_bytes,
        )
        if not parse_result.success:
            return ResumeAnalysisResult(
                success=False,
                parse_result=parse_result,
                warnings=list(parse_result.warnings),
                error_type=f"parse_{parse_result.status.value.lower()}",
                error_message=parse_result.error_message or "Resume parsing failed.",
            )

        analysis = self.analyze_resume_text(
            resume_text=parse_result.text,
            filename=parse_result.metadata.filename,
            target_role=target_role,
            preferred_location=preferred_location,
        )
        analysis.parse_result = parse_result
        return analysis

    def analyze_resume_file(
        self,
        file_path: Path | str,
        mime_type: str | None = None,
        target_role: str | None = None,
        preferred_location: str | None = None,
        max_bytes: int = MAX_RESUME_BYTES,
    ) -> ResumeAnalysisResult:
        """Parse a local resume file and run structured Gemini extraction."""
        parse_result = parse_resume_file(
            file_path=file_path,
            mime_type=mime_type,
            max_bytes=max_bytes,
        )
        if not parse_result.success:
            return ResumeAnalysisResult(
                success=False,
                parse_result=parse_result,
                warnings=list(parse_result.warnings),
                error_type=f"parse_{parse_result.status.value.lower()}",
                error_message=parse_result.error_message or "Resume parsing failed.",
            )

        analysis = self.analyze_resume_text(
            resume_text=parse_result.text,
            filename=parse_result.metadata.filename,
            target_role=target_role,
            preferred_location=preferred_location,
        )
        analysis.parse_result = parse_result
        return analysis


def apply_candidate_corrections(
    extracted_profile: CandidateProfile,
    updates: dict[str, Any],
    confirm: bool = True,
) -> CandidateProfile:
    """Apply candidate edits to an extracted profile and optionally mark it verified."""
    merged = extracted_profile.model_dump()
    for key, value in updates.items():
        if key in {"candidate_id", "source_resume_filename"}:
            continue
        if key in {"location", "preferred_location"} and isinstance(value, str):
            merged[key] = _clean_location_value(value)
        else:
            merged[key] = value

    # Rebuild unified skills from edited technical/soft skills if those were supplied
    if "technical_skills" in updates or "soft_skills" in updates:
        tech = merged.get("technical_skills") or []
        soft = merged.get("soft_skills") or []
        explicit_skills = updates.get("skills") or []
        merged["skills"] = [*explicit_skills, *tech, *soft]

    if confirm:
        merged["is_verified"] = True
        merged["verified_at"] = datetime.now(timezone.utc)
    else:
        merged["is_verified"] = False
        merged["verified_at"] = None

    return CandidateProfile.model_validate(merged)


def get_profile_storage_dir(settings: Settings | None = None) -> Path:
    active = settings or load_settings()
    profile_dir = active.project_root / "data" / "candidate_profiles"
    profile_dir.mkdir(parents=True, exist_ok=True)
    return profile_dir


def save_confirmed_profile(
    profile: CandidateProfile,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> Path:
    """Persist a candidate-verified `CandidateProfile` to local JSON storage."""
    if not profile.is_verified:
        raise ValueError("Only candidate-verified profiles can be saved as confirmed.")

    target_dir = storage_dir or get_profile_storage_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)

    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", profile.candidate_id.strip()).strip("_") or "candidate"
    payload = profile.model_dump_json(indent=2)
    latest_path = ensure_contained_path(target_dir, target_dir / "confirmed_candidate_profile.json")
    atomic_write_text(latest_path, payload)

    by_id_path = ensure_contained_path(target_dir, target_dir / f"{safe_id}.json")
    atomic_write_text(by_id_path, payload)

    logger.info("Saved confirmed candidate profile '%s' to local JSON.", safe_id)
    return latest_path


def load_confirmed_profile(
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> CandidateProfile | None:
    """Load the latest confirmed `CandidateProfile` from local JSON if it exists."""
    target_dir = storage_dir or get_profile_storage_dir(settings)
    latest_path = target_dir / "confirmed_candidate_profile.json"
    if not latest_path.is_file():
        return None
    try:
        raw = latest_path.read_text(encoding="utf-8")
        return CandidateProfile.model_validate_json(raw)
    except (OSError, ValueError, ValidationError):
        logger.warning("Failed to parse confirmed candidate profile JSON; returning None.")
        return None
