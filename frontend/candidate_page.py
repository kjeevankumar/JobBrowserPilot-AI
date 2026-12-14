"""Streamlit Candidate Profile page: resume upload, extraction review, corrections, and confirmation."""

from __future__ import annotations

import json
import re
from typing import Any

import streamlit as st
from pydantic import ValidationError

from agents.resume_analyzer import (
    ResumeAnalyzerAgent,
    apply_candidate_corrections,
    load_confirmed_profile,
    save_confirmed_profile,
)
from config.settings import Settings
from frontend.ui_helpers import (
    clear_cached_matches,
    get_tracker_safe,
    navigate_to,
    render_journey_banner,
    render_skill_chips,
)
from schemas.candidate import CandidateProfile, EducationItem, ExperienceItem, ProjectItem
from services.local_fallback import extract_profile_locally


def _parse_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _parse_lines(raw: str) -> list[str]:
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _parse_optional_float(raw: str) -> float | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        match = re.search(r"(\d+(?:\.\d+)?)", cleaned)
        if match:
            return float(match.group(1))
        raise ValueError(f"Expected a number of years (got '{cleaned}').")


def _dump_json_list(items: list[Any]) -> str:
    return json.dumps([item.model_dump() for item in items], indent=2)


def _render_review_form(profile: CandidateProfile, settings: Settings) -> None:
    if profile.is_verified:
        verified_str = profile.verified_at.strftime("%Y-%m-%d %H:%M UTC") if profile.verified_at else "Verified"
        st.success(f"Profile Status: **Candidate-Verified** ({verified_str})")
    else:
        st.warning(
            "Profile Status: **Extracted (Unverified)** — Review all fields below, correct any gaps or inaccuracies, and click **Confirm & Save Profile**."
        )

    if profile.extraction_warnings:
        with st.expander(f"Extraction Warnings ({len(profile.extraction_warnings)})", expanded=True):
            for warning in profile.extraction_warnings:
                st.warning(warning)

    form_nonce = int(st.session_state.get("candidate_form_nonce", 0))

    with st.form("candidate_review_form"):
        st.subheader("1. Personal & Target Preferences")
        col1, col2 = st.columns(2)
        with col1:
            full_name = st.text_input(
                "Full Name",
                value=profile.full_name or "",
                key=f"cand_full_name_{form_nonce}",
                autocomplete="name",
            )
            email = st.text_input(
                "Email",
                value=profile.email or "",
                key=f"cand_email_{form_nonce}",
                autocomplete="email",
            )
            phone = st.text_input(
                "Phone",
                value=profile.phone or "",
                key=f"cand_phone_{form_nonce}",
                autocomplete="tel",
            )
            location = st.text_input(
                "Current Location",
                value=profile.location or "",
                key=f"cand_location_{form_nonce}",
                autocomplete="address-level2",
            )
        with col2:
            target_role = st.text_input(
                "Target Role",
                value=profile.target_role or "",
                key=f"cand_target_role_{form_nonce}",
                autocomplete="organization-title",
            )
            pref_loc_val = profile.preferred_location or ""
            if pref_loc_val.strip().lower() in {"location", "preferred location"}:
                pref_loc_val = ""
            preferred_location = st.text_input(
                "Preferred Job Location",
                value=pref_loc_val,
                key=f"cand_pref_loc_{form_nonce}",
                placeholder="e.g. Remote, Hyderabad, Berlin (leave blank for all)",
                autocomplete="address-level2",
            )
            exp_years_raw = st.text_input(
                "Total Experience (Years — leave blank if unknown/ambiguous)",
                value="" if profile.experience_years is None else str(profile.experience_years),
                key=f"cand_exp_years_{form_nonce}",
                autocomplete="off",
            )
            st.caption(f"Source resume: `{profile.source_resume_filename}`")

        st.subheader("2. Skills, Certifications & Achievements")
        tech_default = ", ".join(profile.technical_skills or profile.skills)
        soft_default = ", ".join(profile.soft_skills)
        technical_skills_raw = st.text_area(
            "Technical Skills (comma-separated)",
            value=tech_default,
            key=f"cand_tech_skills_{form_nonce}",
            height=80,
        )
        soft_skills_raw = st.text_area(
            "Soft Skills (comma-separated)",
            value=soft_default,
            key=f"cand_soft_skills_{form_nonce}",
            height=68,
        )
        col_c, col_a = st.columns(2)
        with col_c:
            certifications_raw = st.text_area(
                "Certifications (one per line)",
                value="\n".join(profile.certifications),
                key=f"cand_certs_{form_nonce}",
                height=90,
            )
        with col_a:
            achievements_raw = st.text_area(
                "Achievements (one per line)",
                value="\n".join(profile.achievements),
                key=f"cand_achievements_{form_nonce}",
                height=90,
            )

        st.subheader("3. Experience, Education & Projects (Editable JSON)")
        experience_json = st.text_area(
            "Work Experience & Internships (JSON list)",
            value=_dump_json_list(profile.experience),
            key=f"cand_exp_json_{form_nonce}",
            height=180,
        )
        education_json = st.text_area(
            "Education (JSON list)",
            value=_dump_json_list(profile.education),
            key=f"cand_edu_json_{form_nonce}",
            height=140,
        )
        projects_json = st.text_area(
            "Projects (JSON list)",
            value=_dump_json_list(profile.projects),
            key=f"cand_proj_json_{form_nonce}",
            height=140,
        )

        submitted = st.form_submit_button("Confirm & Save Candidate Profile", type="primary")

    if submitted:
        try:
            exp_years = _parse_optional_float(exp_years_raw)
            parsed_experience = [
                ExperienceItem.model_validate(item) for item in json.loads(experience_json or "[]")
            ]
            parsed_education = [
                EducationItem.model_validate(item) for item in json.loads(education_json or "[]")
            ]
            parsed_projects = [
                ProjectItem.model_validate(item) for item in json.loads(projects_json or "[]")
            ]
            updates = {
                "full_name": full_name.strip() or None,
                "email": email.strip() or None,
                "phone": phone.strip() or None,
                "location": location.strip() or None,
                "target_role": target_role.strip() or None,
                "preferred_location": preferred_location.strip() or None,
                "experience_years": exp_years,
                "technical_skills": _parse_csv(technical_skills_raw),
                "soft_skills": _parse_csv(soft_skills_raw),
                "certifications": _parse_lines(certifications_raw),
                "achievements": _parse_lines(achievements_raw),
                "experience": [item.model_dump() for item in parsed_experience],
                "education": [item.model_dump() for item in parsed_education],
                "projects": [item.model_dump() for item in parsed_projects],
            }
            confirmed = apply_candidate_corrections(profile, updates, confirm=True)
            saved_path = save_confirmed_profile(confirmed, settings=settings)
            st.session_state["active_candidate_profile"] = confirmed
            st.session_state["confirmed_candidate_profile"] = confirmed
            st.session_state["candidate_form_nonce"] = int(
                st.session_state.get("candidate_form_nonce", 0)
            ) + 1
            clear_cached_matches(settings)
            active_wf = st.session_state.get("active_workflow_state")
            if active_wf is not None and getattr(active_wf, "error_category", None) == "missing_candidate_profile":
                st.session_state.pop("active_workflow_state", None)
            try:
                display_path = str(saved_path.relative_to(settings.project_root))
            except ValueError:
                display_path = saved_path.name
            st.session_state["profile_saved_notice"] = {
                "candidate_id": confirmed.candidate_id,
                "full_name": confirmed.full_name or "Candidate",
                "target_role": confirmed.target_role or "Not set",
                "skills_count": len(confirmed.technical_skills or confirmed.skills),
                "display_path": display_path,
            }
            st.rerun()
        except (ValueError, json.JSONDecodeError, ValidationError) as exc:
            st.error(f"Could not validate your edits: {exc}")


def render_candidate_page(settings: Settings) -> None:
    """Render the Candidate Profile upload, extraction, and verification screen."""
    st.header("Candidate Profile")
    st.caption(
        "Upload a PDF or DOCX resume, inspect Gemini-extracted facts, make corrections, and confirm."
    )
    tracker, _ = get_tracker_safe(settings)
    render_journey_banner(settings=settings, tracker=tracker, current_page="Candidate Profile")

    saved_notice = st.session_state.pop("profile_saved_notice", None)
    if saved_notice:
        st.toast(
            f"Profile saved & verified ({saved_notice['candidate_id']})!",
            icon="✅",
        )
        st.success(
            f"**Profile Saved & Confirmed (`{saved_notice['candidate_id']}`)** — "
            f"Name: `{saved_notice['full_name']}` | Target Role: `{saved_notice['target_role']}` | "
            f"Technical Skills: `{saved_notice['skills_count']}` | "
            f"Saved to `{saved_notice['display_path']}`."
        )
        nav_c1, nav_c2 = st.columns(2)
        with nav_c1:
            if st.button("Next: Discover Jobs →", type="primary", use_container_width=True, key="cand_next_jobs"):
                navigate_to("Discover Jobs")
        with nav_c2:
            if st.button("Or Run Full Pipeline on Dashboard →", use_container_width=True, key="cand_next_dash"):
                navigate_to("Dashboard")

    if st.session_state.get("confirmed_candidate_profile") is None:
        existing = load_confirmed_profile(settings=settings)
        if existing is not None:
            st.session_state["confirmed_candidate_profile"] = existing
            st.session_state.setdefault("active_candidate_profile", existing)
    elif st.session_state.get("active_candidate_profile") is None:
        st.session_state["active_candidate_profile"] = st.session_state["confirmed_candidate_profile"]

    with st.container(border=True):
        st.subheader("Upload & Analyze Resume")
        uploaded = st.file_uploader(
            "Choose your resume (PDF or DOCX, text-based)",
            type=["pdf", "docx"],
        )
        col1, col2 = st.columns(2)
        with col1:
            pref_role = st.text_input(
                "Target Role (optional)",
                key="upload_target_role",
                autocomplete="organization-title",
            )
        with col2:
            pref_loc = st.text_input(
                "Preferred Location (optional)",
                key="upload_pref_location",
                autocomplete="address-level2",
            )

        if st.button("Parse & Extract Profile", type="primary"):
            if uploaded is None:
                st.warning("Please upload a PDF or DOCX file first.")
            else:
                file_bytes = uploaded.getvalue()
                analyzer = ResumeAnalyzerAgent(settings=settings)
                with st.spinner("Parsing resume and extracting structured profile..."):
                    result = analyzer.analyze_resume_bytes(
                        file_bytes=file_bytes,
                        filename=uploaded.name,
                        mime_type=getattr(uploaded, "type", None),
                        target_role=pref_role or None,
                        preferred_location=pref_loc or None,
                    )

                if result.parse_result is not None:
                    meta = result.parse_result.metadata
                    st.caption(
                        f"Parsed `{meta.filename}` | Status: `{result.parse_result.status.value}` | "
                        f"Words: {meta.word_count} | Size: {meta.file_size_bytes} bytes"
                    )

                if (
                    (not result.success or result.profile is None)
                    and result.parse_result is not None
                    and result.parse_result.success
                    and result.error_type in {"service_unavailable", "quota_exceeded", "timeout"}
                ):
                    fallback_prof = extract_profile_locally(
                        resume_text=result.parse_result.text,
                        filename=uploaded.name,
                        target_role=pref_role or None,
                        preferred_location=pref_loc or None,
                        reason=result.error_message or "Gemini AI was temporarily busy (503).",
                    )
                    st.session_state["active_candidate_profile"] = fallback_prof
                    st.session_state["candidate_form_nonce"] = int(
                        st.session_state.get("candidate_form_nonce", 0)
                    ) + 1
                    st.warning("Gemini AI was temporarily busy (503). Extracted basic details locally — review and confirm below.")
                elif not result.success or result.profile is None:
                    st.error(result.error_message or "Resume analysis failed.")
                else:
                    st.session_state["active_candidate_profile"] = result.profile
                    st.session_state["candidate_form_nonce"] = int(
                        st.session_state.get("candidate_form_nonce", 0)
                    ) + 1
                    st.toast("Resume extracted! Review & confirm below.", icon="📄")
                    st.success("Extraction complete! Review and confirm your profile below.")

    active_profile: CandidateProfile | None = st.session_state.get("active_candidate_profile")
    if active_profile is not None:
        st.divider()
        with st.expander("Profile Summary Snapshot", expanded=active_profile.is_verified):
            sc1, sc2, sc3 = st.columns(3)
            with sc1:
                st.write(f"**Name:** {active_profile.full_name or '—'}")
                st.write(f"**Email:** {active_profile.email or '—'}")
            with sc2:
                st.write(f"**Target Role:** {active_profile.target_role or '—'}")
                st.write(f"**Preferred Location:** {active_profile.preferred_location or '—'}")
            with sc3:
                exp_str = f"{active_profile.experience_years:g} yrs" if active_profile.experience_years is not None else "Unspecified"
                st.write(f"**Experience:** {exp_str}")
                st.write(f"**Roles / Projects:** {len(active_profile.experience)} / {len(active_profile.projects)}")
            st.write("**Extracted Skills:**")
            render_skill_chips(active_profile.technical_skills or active_profile.skills)
            if active_profile.is_verified:
                if st.button("Proceed to Discover Jobs →", type="primary", key="cand_verified_next_jobs"):
                    navigate_to("Discover Jobs")
        _render_review_form(active_profile, settings)
    else:
        st.info("Upload and extract a resume above to review your candidate profile.")
