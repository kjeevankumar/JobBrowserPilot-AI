"""Job Matching Agent: deterministic, weighted, explainable candidate-to-job matching."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError
from rapidfuzz import fuzz

from config.settings import Settings, atomic_write_text, load_settings
from schemas.candidate import CandidateProfile, ExperienceItem
from schemas.job import JobPosting
from schemas.matching import JobMatch

logger = logging.getLogger("browserpilot.job_matcher")

SCORING_VERSION = "1.0.0"

WEIGHT_SKILLS = 0.50
WEIGHT_EXPERIENCE = 0.20
WEIGHT_ROLE = 0.15
WEIGHT_LOCATION = 0.10
WEIGHT_EDUCATION = 0.05

_FUZZY_RELATED_THRESHOLD = 82.0
_MIN_FUZZY_TOKEN_LEN = 4

# Controlled skill alias normalization map (lowercase cleaned key -> canonical lowercase form)
SKILL_ALIASES: dict[str, str] = {
    "js": "javascript",
    "ecmascript": "javascript",
    "ts": "typescript",
    "py": "python",
    "python3": "python",
    "ml": "machine learning",
    "dl": "deep learning",
    "nlp": "natural language processing",
    "genai": "generative ai",
    "gen ai": "generative ai",
    "llm": "large language models",
    "llms": "large language models",
    "k8s": "kubernetes",
    "postgres": "postgresql",
    "pg": "postgresql",
    "psql": "postgresql",
    "node": "node.js",
    "nodejs": "node.js",
    "reactjs": "react",
    "react.js": "react",
    "vuejs": "vue",
    "vue.js": "vue",
    "angularjs": "angular",
    "nextjs": "next.js",
    "rest": "rest api",
    "restful": "rest api",
    "restful api": "rest api",
    "restful apis": "rest api",
    "rest apis": "rest api",
    "amazon web services": "aws",
    "google cloud": "gcp",
    "google cloud platform": "gcp",
    "microsoft azure": "azure",
    "sklearn": "scikit-learn",
    "scikit learn": "scikit-learn",
    "tf": "tensorflow",
    "cv": "computer vision",
    "cicd": "ci/cd",
    "ci cd": "ci/cd",
    "golang": "go",
    "py-test": "pytest",
    "cpp": "c++",
    "csharp": "c#",
    "c sharp": "c#",
    "ms sql": "sql server",
    "mssql": "sql server",
    "rag": "retrieval-augmented generation",
    "retrieval augmented generation": "retrieval-augmented generation",
    "retrieval-augmented generation (rag)": "retrieval-augmented generation",
    "huggingface": "hugging face",
    "websocket’s": "websockets",
    "websocket's": "websockets",
    "websocket": "websockets",
    "gemini api": "gemini",
    "google gemini": "gemini",
    "google gemini api": "gemini",
    "claude": "anthropic",
    "anthropic / claude": "anthropic",
    "wandb": "weights & biases",
    "model context protocol": "mcp",
    "eda": "exploratory data analysis",
    "chromadb": "chroma",
    "tailwind css": "tailwind",
}

# Tightly scoped sibling technologies (never treated as exact matches)
_RELATED_SKILL_GROUPS: list[set[str]] = [
    {"postgresql", "mysql", "sqlite", "sql server"},
    {"fastapi", "flask", "django"},
    {"react", "vue", "angular", "next.js"},
    {"aws", "gcp", "azure"},
    {"pytorch", "tensorflow", "keras"},
    {"docker", "podman", "kubernetes"},
    {"pytest", "unittest"},
    {"chroma", "pinecone", "qdrant", "faiss", "pgvector", "vector databases"},
]

# Controlled asymmetric implications: candidate holding key implies partial familiarity with values
_IMPLIED_RELATED_SKILLS: dict[str, set[str]] = {
    "postgresql": {"sql"},
    "mysql": {"sql"},
    "sqlite": {"sql"},
    "sql server": {"sql"},
    "pytorch": {"deep learning", "machine learning"},
    "tensorflow": {"deep learning", "machine learning"},
    "keras": {"deep learning"},
    "cnn": {"deep learning", "computer vision"},
    "rnn": {"deep learning"},
    "lstm": {"deep learning"},
    "langchain": {"ai agents", "large language models"},
    "langgraph": {"ai agents", "large language models"},
    "fastapi": {"rest api", "python"},
    "flask": {"rest api", "python"},
    "django": {"rest api", "python"},
    "scikit-learn": {"machine learning"},
}

_SKILL_QUALIFIER_SUFFIX_RE = re.compile(
    r"\s+(?:fundamentals|concepts|basics)$",
    re.IGNORECASE,
)
_SKILL_PAREN_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")

_ROLE_SYNONYMS: dict[str, str] = {
    "swe": "software engineer",
    "dev": "developer",
    "eng": "engineer",
    "mgr": "manager",
    "sr": "senior",
    "jr": "junior",
    "ml": "machine learning",
    "ai": "artificial intelligence",
    "dl": "deep learning",
    "genai": "generative ai",
    "llm": "large language models",
    "llms": "large language models",
    "qa": "quality assurance",
    "sdet": "quality assurance automation",
    "fullstack": "full stack",
    "full-stack": "full stack",
    "backend": "backend",
    "back-end": "backend",
    "frontend": "frontend",
    "front-end": "frontend",
}

_ROLE_STOPWORDS = {
    "senior",
    "sr",
    "junior",
    "jr",
    "lead",
    "staff",
    "principal",
    "intern",
    "internship",
    "associate",
    "entry",
    "level",
    "mid",
    "i",
    "ii",
    "iii",
    "iv",
    "remote",
    "hybrid",
    "sample",
}

_ROLE_FAMILIES: dict[str, set[str]] = {
    "backend_swe": {"software", "backend", "api", "platform", "systems", "python", "java", "go", "developer", "engineer", "programmer"},
    "frontend_swe": {"frontend", "ui", "web", "react", "angular", "vue", "javascript", "typescript", "developer", "engineer"},
    "fullstack_swe": {"full", "stack", "software", "web", "developer", "engineer"},
    "data": {"data", "analytics", "analyst", "etl", "pipeline", "bi", "scientist", "machine", "learning", "ai"},
    "ai_ml": {
        "ai", "artificial", "intelligence", "ml", "machine", "learning", "deep",
        "nlp", "natural", "language", "processing", "llm", "llms", "large", "models",
        "genai", "generative", "rag", "mlops", "applied", "research", "scientist",
        "data", "computer", "vision",
    },
    "qa": {"qa", "quality", "assurance", "test", "testing", "automation", "sdet"},
    "devops": {"devops", "sre", "reliability", "infrastructure", "cloud", "kubernetes", "platform"},
}

_YEARS_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-–to]+\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)", re.I)
_YEARS_SINGLE_RE = re.compile(
    r"(?:minimum\s+(?:of\s+)?|at\s+least\s+)?(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)",
    re.I,
)
_YEAR_4D_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_FRESHER_RE = re.compile(r"\b(fresher|intern|internship|new grad|graduate|entry[- ]level|trainee)\b", re.I)
_SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|manager|director|head|vp|architect)\b",
    re.I,
)
_MONTH_MAP: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH_NAME_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
    re.I,
)
_NUMERIC_YM_RE = re.compile(r"\b(0?[1-9]|1[0-2])[/\-]((?:19|20)\d{2})\b|\b((?:19|20)\d{2})[/\-](0?[1-9]|1[0-2])\b")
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
_IC_TECH_ROLE_WORDS = {"engineer", "developer", "programmer", "scientist", "researcher", "intern", "internship"}
_NON_IC_BUSINESS_WORDS = {
    "executive",
    "sales",
    "recruiter",
    "recruiting",
    "talent",
    "controller",
    "accountant",
    "seo",
    "marketing",
    "counsel",
    "legal",
    "payroll",
    "hr",
    "manager",
    "director",
    "vp",
    "head",
    "designer",
    "strategist",
}
_AI_ML_SPECIALTY_TOKENS = {
    "ai",
    "ml",
    "artificial",
    "intelligence",
    "machine",
    "learning",
    "deep",
    "nlp",
    "llm",
    "llms",
    "large",
    "language",
    "models",
    "genai",
    "generative",
    "rag",
    "applied",
    "cv",
    "vision",
    "mlops",
}
_EDU_JOB_PHD_RE = re.compile(r"\bph\.?d\.?\b|\bdoctorate\b", re.I)
_EDU_JOB_MASTERS_RE = re.compile(r"\bmaster'?s\b|\bm\.s\.c?\.?(?=\s|,|;|\)|/|$)|\bm\.sc\.?\b", re.I)
_EDU_JOB_BACHELORS_RE = re.compile(
    r"\bbachelor'?s\b|\bb\.s\.c?\.?(?=\s|,|;|\)|/|$)|\bb\.sc\.?\b|\bb\.tech\b|\bb\.e\.(?=\s|,|;|\)|/|$)|"
    r"\b(?:university|college|cs|computer\s+science|engineering)\s+degree\b|\bdegree\s+in\b",
    re.I,
)
_EDU_CAND_PHD_RE = re.compile(r"\bph\.?d\.?\b|\bdoctorate\b", re.I)
_EDU_CAND_MASTERS_RE = re.compile(r"\bmaster'?s?\b|\bm\.?s\.?\b|\bm\.?sc\.?\b|\bm\.?tech\b", re.I)
_EDU_CAND_BACHELORS_RE = re.compile(
    r"\bbachelor'?s?\b|\bb\.?s\.?\b|\bb\.?sc\.?\b|\bb\.?tech\b|\bb\.?e\.?\b",
    re.I,
)


class DimensionScore(BaseModel):
    """Transparent result for a single weighted matching dimension."""

    raw_score: float = Field(ge=0.0, le=100.0)
    weight: float = Field(ge=0.0, le=1.0)
    weighted_points: float = Field(ge=0.0, le=100.0)
    summary: str
    is_missing_data: bool = False
    warnings: list[str] = Field(default_factory=list)


class SkillMatchDetails(BaseModel):
    """Detailed breakdown of skill matching."""

    dimension: DimensionScore
    matched_required: list[str] = Field(default_factory=list)
    missing_required: list[str] = Field(default_factory=list)
    matched_preferred: list[str] = Field(default_factory=list)
    missing_preferred: list[str] = Field(default_factory=list)
    related_skills: list[str] = Field(default_factory=list)


class MatchFilter(BaseModel):
    """Filter criteria for ranking and displaying job matches."""

    min_score: float = Field(default=0.0, ge=0.0, le=100.0)
    role_query: str = ""
    location_query: str = ""
    experience_query: str = ""
    include_sample: bool = True


class RankedJobMatch(BaseModel):
    """Pairs a normalized `JobPosting` with its `JobMatch` for UI and downstream phases."""

    job: JobPosting
    match: JobMatch


class MatchBatchResult(BaseModel):
    """Ranked matches with genuine and sample postings explicitly separated."""

    real_matches: list[RankedJobMatch] = Field(default_factory=list)
    sample_matches: list[RankedJobMatch] = Field(default_factory=list)
    scoring_version: str = SCORING_VERSION


def normalize_skill(skill: str) -> str:
    """Normalize whitespace, punctuation, qualifiers, and controlled aliases for skill comparison."""
    cleaned = " ".join(skill.strip().lower().replace("_", " ").split())
    if cleaned in SKILL_ALIASES:
        return SKILL_ALIASES[cleaned]
    collapsed = " ".join(cleaned.replace("-", " ").split())
    if collapsed in SKILL_ALIASES:
        return SKILL_ALIASES[collapsed]

    without_paren = _SKILL_PAREN_SUFFIX_RE.sub("", cleaned).strip()
    if without_paren and without_paren != cleaned:
        if without_paren in SKILL_ALIASES:
            return SKILL_ALIASES[without_paren]
        cleaned = without_paren

    without_qual = _SKILL_QUALIFIER_SUFFIX_RE.sub("", cleaned).strip()
    if without_qual and without_qual != cleaned:
        if without_qual in SKILL_ALIASES:
            return SKILL_ALIASES[without_qual]
        cleaned = without_qual

    collapsed = " ".join(cleaned.replace("-", " ").split())
    return SKILL_ALIASES.get(collapsed, cleaned)


def _find_related_skill(target_norm: str, candidate_map: dict[str, str]) -> str | None:
    """Find a controlled fuzzy, implied, or sibling-group skill match (never an exact match)."""
    for cand_norm, cand_orig in candidate_map.items():
        if target_norm in _IMPLIED_RELATED_SKILLS.get(cand_norm, set()):
            return cand_orig

    for group in _RELATED_SKILL_GROUPS:
        if target_norm in group:
            for cand_norm, cand_orig in candidate_map.items():
                if cand_norm in group and cand_norm != target_norm:
                    return cand_orig

    if len(target_norm) < _MIN_FUZZY_TOKEN_LEN:
        return None

    target_cmp = target_norm.replace("-", " ").replace("/", " ")
    best_score = 0.0
    best_orig: str | None = None
    for cand_norm, cand_orig in candidate_map.items():
        if len(cand_norm) < _MIN_FUZZY_TOKEN_LEN:
            continue
        cand_cmp = cand_norm.replace("-", " ").replace("/", " ")
        ratio = fuzz.ratio(target_cmp, cand_cmp)
        if ratio >= _FUZZY_RELATED_THRESHOLD and ratio > best_score:
            best_score = ratio
            best_orig = cand_orig
    return best_orig


def score_skills(candidate: CandidateProfile, job: JobPosting) -> SkillMatchDetails:
    """Score skill alignment (50% weight) separating required, preferred, and related skills."""
    proj_tech = [tech for proj in candidate.projects for tech in proj.technologies]
    cand_raw = [*candidate.skills, *candidate.technical_skills, *candidate.soft_skills, *proj_tech]
    cand_map: dict[str, str] = {}
    for s in cand_raw:
        norm = normalize_skill(s)
        if norm and norm not in cand_map:
            cand_map[norm] = s.strip()

    req_skills = list(job.required_skills)
    pref_skills = list(job.preferred_skills)

    if not req_skills and not pref_skills:
        warning = "Job posting did not list structured required or preferred skills; skill score is neutral."
        dim = DimensionScore(
            raw_score=50.0,
            weight=WEIGHT_SKILLS,
            weighted_points=round(50.0 * WEIGHT_SKILLS, 2),
            summary="No structured skill requirements listed by job",
            is_missing_data=True,
            warnings=[warning],
        )
        return SkillMatchDetails(dimension=dim)

    if not cand_map:
        warning = "Candidate profile lists no skills."
        dim = DimensionScore(
            raw_score=0.0,
            weight=WEIGHT_SKILLS,
            weighted_points=0.0,
            summary="No candidate skills provided to match against job requirements",
            is_missing_data=True,
            warnings=[warning],
        )
        return SkillMatchDetails(
            dimension=dim,
            missing_required=req_skills,
            missing_preferred=pref_skills,
        )

    matched_req: list[str] = []
    missing_req: list[str] = []
    matched_pref: list[str] = []
    missing_pref: list[str] = []
    related: list[str] = []

    req_points = 0.0
    for req in req_skills:
        norm_req = normalize_skill(req)
        if norm_req in cand_map:
            matched_req.append(req)
            req_points += 1.0
        else:
            rel = _find_related_skill(norm_req, cand_map)
            if rel is not None:
                related.append(f"{req} (related: {rel})")
                missing_req.append(req)
                req_points += 0.45
            else:
                missing_req.append(req)

    pref_points = 0.0
    for pref in pref_skills:
        norm_pref = normalize_skill(pref)
        if norm_pref in cand_map:
            matched_pref.append(pref)
            pref_points += 1.0
        else:
            rel = _find_related_skill(norm_pref, cand_map)
            if rel is not None:
                related.append(f"{pref} (related: {rel})")
                missing_preferred_item = pref
                missing_pref.append(missing_preferred_item)
                pref_points += 0.45
            else:
                missing_pref.append(pref)

    req_ratio = (req_points / len(req_skills)) if req_skills else None
    pref_ratio = (pref_points / len(pref_skills)) if pref_skills else None

    if req_ratio is not None and pref_ratio is not None:
        raw_score = (0.80 * req_ratio + 0.20 * pref_ratio) * 100.0
    elif req_ratio is not None:
        raw_score = req_ratio * 100.0
    else:
        raw_score = (pref_ratio or 0.0) * 100.0

    raw_score = round(min(max(raw_score, 0.0), 100.0), 2)
    summary = (
        f"Matched {len(matched_req)}/{len(req_skills)} required skills"
        + (f" and {len(matched_pref)}/{len(pref_skills)} preferred skills" if pref_skills else "")
    )
    return SkillMatchDetails(
        dimension=DimensionScore(
            raw_score=raw_score,
            weight=WEIGHT_SKILLS,
            weighted_points=round(raw_score * WEIGHT_SKILLS, 2),
            summary=summary,
        ),
        matched_required=matched_req,
        missing_required=missing_req,
        matched_preferred=matched_pref,
        missing_preferred=missing_pref,
        related_skills=related,
    )


def _parse_year_month(date_str: str | None) -> tuple[int, int | None] | None:
    if not date_str:
        return None
    ym_m = _NUMERIC_YM_RE.search(date_str)
    if ym_m:
        if ym_m.group(1) and ym_m.group(2):
            return int(ym_m.group(2)), int(ym_m.group(1))
        if ym_m.group(3) and ym_m.group(4):
            return int(ym_m.group(3)), int(ym_m.group(4))
    year_m = _YEAR_4D_RE.search(date_str)
    if not year_m:
        return None
    year = int(year_m.group(1))
    month_m = _MONTH_NAME_RE.search(date_str)
    month = _MONTH_MAP.get(month_m.group(1).lower()) if month_m else None
    return year, month


def _compute_item_interval(item: ExperienceItem, now: datetime) -> tuple[int, int] | None:
    start = _parse_year_month(item.start_date)
    if start is None:
        return None
    start_yr, start_mo = start
    if item.is_current:
        end_yr, end_mo = now.year, now.month
    else:
        end = _parse_year_month(item.end_date)
        if end is None:
            return None
        end_yr, end_mo = end

    if start_mo is not None and end_mo is not None:
        start_abs = start_yr * 12 + start_mo
        end_abs = end_yr * 12 + end_mo
    else:
        start_abs = start_yr * 12 + 1
        end_abs = end_yr * 12 + 1
    if end_abs < start_abs:
        return None
    if start_mo is not None and end_mo is not None and end_abs == start_abs:
        end_abs = start_abs + 1
    return start_abs, end_abs


def _supported_experience_years(candidate: CandidateProfile) -> float | None:
    """Return candidate professional experience years without counting projects or guessing."""
    if candidate.experience_years is not None:
        return candidate.experience_years

    if not candidate.experience:
        return None

    now = datetime.now(timezone.utc)
    intervals: list[tuple[int, int]] = []
    for item in candidate.experience:
        interval = _compute_item_interval(item, now)
        if interval is None:
            return None
        intervals.append(interval)

    intervals.sort()
    merged: list[tuple[int, int]] = []
    for s, e in intervals:
        if not merged or s > merged[-1][1]:
            merged.append((s, e))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))

    total_months = sum(e - s for s, e in merged)
    return round(total_months / 12.0, 2)


def _compute_item_years(item: ExperienceItem, current_year: int) -> float | None:
    interval = _compute_item_interval(item, datetime(current_year, 1, 1, tzinfo=timezone.utc))
    if interval is None:
        return None
    return round((interval[1] - interval[0]) / 12.0, 2)


def _parse_job_experience_req(job: JobPosting) -> tuple[str, float | None]:
    """Classify job experience requirement as ('fresher', 0.0), ('min_years', N), or ('unknown', None)."""
    if job.requirements and job.requirements.min_years_experience is not None:
        val = job.requirements.min_years_experience
        if val <= 0.5:
            return "fresher", 0.0
        return "min_years", val

    desc_window = job.description[:6000]
    if _FRESHER_RE.search(job.title) or _FRESHER_RE.search(job.experience_requirement or ""):
        return "fresher", 0.0

    for snippet in (job.experience_requirement or "", desc_window):
        range_m = _YEARS_RANGE_RE.search(snippet)
        if range_m:
            low = float(range_m.group(1))
            return ("fresher", 0.0) if low == 0.0 else ("min_years", low)
        single_m = _YEARS_SINGLE_RE.search(snippet)
        if single_m:
            val = float(single_m.group(1))
            return ("fresher", 0.0) if val == 0.0 else ("min_years", val)

    if not _SENIOR_TITLE_RE.search(job.title) and _FRESHER_RE.search(desc_window[:1500]):
        return "fresher", 0.0
    return "unknown", None


def score_experience(candidate: CandidateProfile, job: JobPosting) -> DimensionScore:
    """Score experience compatibility (20% weight) without fabricating candidate years."""
    req_kind, min_years = _parse_job_experience_req(job)
    cand_years = _supported_experience_years(candidate)

    if req_kind == "fresher":
        if cand_years is None or cand_years <= 2.0:
            return DimensionScore(
                raw_score=100.0,
                weight=WEIGHT_EXPERIENCE,
                weighted_points=round(100.0 * WEIGHT_EXPERIENCE, 2),
                summary="Eligible for fresher / internship / entry-level role",
            )
        if cand_years <= 4.0:
            return DimensionScore(
                raw_score=85.0,
                weight=WEIGHT_EXPERIENCE,
                weighted_points=round(85.0 * WEIGHT_EXPERIENCE, 2),
                summary=f"Meets entry-level scope ({cand_years:g} yrs supported experience)",
            )
        return DimensionScore(
            raw_score=70.0,
            weight=WEIGHT_EXPERIENCE,
            weighted_points=round(70.0 * WEIGHT_EXPERIENCE, 2),
            summary=f"May exceed entry-level scope ({cand_years:g} yrs supported experience)",
        )

    if req_kind == "unknown" or min_years is None:
        return DimensionScore(
            raw_score=65.0,
            weight=WEIGHT_EXPERIENCE,
            weighted_points=round(65.0 * WEIGHT_EXPERIENCE, 2),
            summary="Experience requirement not specified by job posting",
            is_missing_data=True,
            warnings=["Job posting did not specify a minimum years-of-experience requirement."],
        )

    if cand_years is None:
        return DimensionScore(
            raw_score=50.0,
            weight=WEIGHT_EXPERIENCE,
            weighted_points=round(50.0 * WEIGHT_EXPERIENCE, 2),
            summary=f"Unknown candidate experience vs {min_years:g}+ yrs required",
            is_missing_data=True,
            warnings=[
                "Candidate professional experience duration is unconfirmed (projects are not counted as work experience)."
            ],
        )

    if cand_years >= min_years:
        raw = 100.0
        summary = f"Meets experience requirement ({cand_years:g} yrs vs {min_years:g}+ yrs required)"
    elif cand_years >= max(0.0, min_years - 1.0):
        raw = 75.0
        summary = f"Close to experience requirement ({cand_years:g} yrs vs {min_years:g}+ yrs required)"
    elif cand_years > 0.0:
        raw = 40.0
        summary = f"Below experience requirement ({cand_years:g} yrs vs {min_years:g}+ yrs required)"
    else:
        raw = 20.0
        summary = f"Insufficient professional experience (0 yrs vs {min_years:g}+ yrs required)"

    return DimensionScore(
        raw_score=raw,
        weight=WEIGHT_EXPERIENCE,
        weighted_points=round(raw * WEIGHT_EXPERIENCE, 2),
        summary=summary,
    )


def _normalize_role_tokens(title: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", title.lower())
    tokens: list[str] = []
    for raw in cleaned.split():
        mapped = _ROLE_SYNONYMS.get(raw, raw)
        for sub in mapped.split():
            if sub and sub not in _ROLE_STOPWORDS:
                tokens.append(sub)
    return tokens


def _role_families(tokens: set[str]) -> set[str]:
    matched: set[str] = set()
    for family, keywords in _ROLE_FAMILIES.items():
        if tokens & keywords:
            matched.add(family)
    return matched


def score_role_relevance(candidate: CandidateProfile, job: JobPosting) -> DimensionScore:
    """Score job title / role relevance (15% weight) without conflating unrelated roles."""
    ref_title = candidate.target_role
    source_label = "target role"
    if not ref_title and candidate.experience:
        ref_title = candidate.experience[0].title
        source_label = "most recent experience title"

    if not ref_title:
        return DimensionScore(
            raw_score=50.0,
            weight=WEIGHT_ROLE,
            weighted_points=round(50.0 * WEIGHT_ROLE, 2),
            summary="Candidate target role not specified",
            is_missing_data=True,
            warnings=["Candidate target role is missing; role relevance is neutral."],
        )

    job_tokens = _normalize_role_tokens(job.title)
    role_variants = [part.strip() for part in re.split(r"[,/|]+", ref_title) if part.strip()] or [ref_title]
    if not job_tokens or not any(_normalize_role_tokens(v) for v in role_variants):
        return DimensionScore(
            raw_score=50.0,
            weight=WEIGHT_ROLE,
            weighted_points=round(50.0 * WEIGHT_ROLE, 2),
            summary="Role title tokens could not be compared",
            is_missing_data=True,
        )

    job_raw_words = set(re.findall(r"[a-z0-9]+", job.title.lower()))
    job_set = set(job_tokens)
    job_str = " ".join(job_tokens)
    job_families = _role_families(job_set)
    specific_job = job_set - {"engineer", "developer", "specialist", "analyst", "manager", "architect"}

    best_raw = -1.0
    function_mismatch_detected = False
    for variant in role_variants:
        cand_tokens = _normalize_role_tokens(variant)
        if not cand_tokens:
            continue
        cand_raw_words = set(re.findall(r"[a-z0-9]+", variant.lower()))
        cand_set = set(cand_tokens)
        overlap = len(cand_set & job_set)
        union = len(cand_set | job_set)
        jaccard = overlap / union if union else 0.0

        cand_str = " ".join(cand_tokens)
        fuzzy_sim = fuzz.token_set_ratio(cand_str, job_str) / 100.0

        cand_families = _role_families(cand_set)
        shared_families = cand_families & job_families

        cand_is_ic_tech = bool(cand_raw_words & _IC_TECH_ROLE_WORDS) and not bool(
            cand_raw_words & _NON_IC_BUSINESS_WORDS
        )
        job_has_non_ic = bool(job_raw_words & _NON_IC_BUSINESS_WORDS)
        job_has_ic_tech = bool(job_raw_words & _IC_TECH_ROLE_WORDS)

        if cand_is_ic_tech and job_has_non_ic and not job_has_ic_tech:
            # e.g., candidate wants "AI Engineer", job is "Account Executive, AI Native" or "AI Outcomes Manager"
            function_mismatch_detected = True
            candidate_raw = min(25.0, round(15.0 * jaccard, 2))
            if candidate_raw > best_raw:
                best_raw = candidate_raw
            continue

        # Prevent generic words like "engineer" or "manager" alone from over-scoring unrelated fields
        specific_cand = cand_set - {"engineer", "developer", "specialist", "analyst", "manager", "architect"}
        specific_overlap = specific_cand & specific_job

        if cand_set == job_set:
            candidate_raw = 100.0
        elif specific_overlap and overlap >= 1:
            candidate_raw = min(100.0, round(60.0 + 40.0 * max(jaccard, fuzzy_sim), 2))
        elif "ai_ml" in shared_families and (specific_cand & _AI_ML_SPECIALTY_TOKENS) and (specific_job & _AI_ML_SPECIALTY_TOKENS) and job_has_ic_tech:
            candidate_raw = min(90.0, round(72.0 + 18.0 * fuzzy_sim, 2))
        elif shared_families:
            candidate_raw = round(45.0 + 25.0 * fuzzy_sim, 2)
        else:
            candidate_raw = round(15.0 * jaccard, 2)

        if cand_is_ic_tech and job_has_non_ic and job_has_ic_tech:
            # e.g. "Engineering Manager" / "Lead ML Manager" vs IC "AI Engineer"
            candidate_raw = min(candidate_raw, 55.0)

        if candidate_raw > best_raw:
            best_raw = candidate_raw

    raw = best_raw if best_raw >= 0.0 else 50.0

    if function_mismatch_detected and raw <= 25.0:
        label = f"Role function mismatch with {source_label} ('{ref_title}')"
    elif raw >= 80.0:
        label = f"Strong role alignment with {source_label} ('{ref_title}')"
    elif raw >= 55.0:
        label = f"Moderate role relevance to {source_label} ('{ref_title}')"
    else:
        label = f"Low role overlap with {source_label} ('{ref_title}')"

    return DimensionScore(
        raw_score=raw,
        weight=WEIGHT_ROLE,
        weighted_points=round(raw * WEIGHT_ROLE, 2),
        summary=label,
    )


def _extract_cities(location_text: str) -> list[str]:
    cleaned = re.sub(r"\((?:remote|hybrid|on-site|onsite)\)", "", location_text, flags=re.I)
    cleaned = re.sub(r"\b(?:remote|hybrid|on-site|onsite)\b", "", cleaned, flags=re.I)
    cities: list[str] = []
    for segment in re.split(r"[;|/]+", cleaned):
        primary = segment.split(",")[0].split("-")[0].strip().lower()
        norm = re.sub(r"[^a-z0-9\s]+", "", primary).strip()
        if norm and norm not in cities:
            cities.append(norm)
    return cities


def _normalize_cand_location(raw: str | None) -> str:
    cleaned = (raw or "").strip()
    if cleaned.lower() in _PLACEHOLDER_LOCATIONS:
        return ""
    return cleaned


def score_location(candidate: CandidateProfile, job: JobPosting) -> DimensionScore:
    """Score location compatibility (10% weight) distinguishing Remote, Hybrid, City, Relocation, Unknown."""
    job_loc_raw = (job.location or "").strip()
    cand_loc_raw = _normalize_cand_location(candidate.preferred_location) or _normalize_cand_location(
        candidate.location
    )

    if not job_loc_raw:
        return DimensionScore(
            raw_score=60.0,
            weight=WEIGHT_LOCATION,
            weighted_points=round(60.0 * WEIGHT_LOCATION, 2),
            summary="Unknown location (not specified by job posting)",
            is_missing_data=True,
            warnings=["Job location is unspecified."],
        )

    job_lower = job_loc_raw.lower()
    cand_lower = cand_loc_raw.lower()
    job_is_remote = "remote" in job_lower
    job_is_hybrid = "hybrid" in job_lower

    if job_is_remote and not job_is_hybrid:
        if not cand_lower or "remote" in cand_lower:
            return DimensionScore(
                raw_score=100.0,
                weight=WEIGHT_LOCATION,
                weighted_points=round(100.0 * WEIGHT_LOCATION, 2),
                summary="Remote",
            )
        return DimensionScore(
            raw_score=90.0,
            weight=WEIGHT_LOCATION,
            weighted_points=round(90.0 * WEIGHT_LOCATION, 2),
            summary="Remote (candidate prefers specific location)",
        )

    if not cand_loc_raw:
        return DimensionScore(
            raw_score=60.0,
            weight=WEIGHT_LOCATION,
            weighted_points=round(60.0 * WEIGHT_LOCATION, 2),
            summary=f"Unknown location preference (job location: {job_loc_raw})",
            is_missing_data=True,
            warnings=["Candidate location preference is not set."],
        )

    if cand_lower == job_lower:
        return DimensionScore(
            raw_score=100.0,
            weight=WEIGHT_LOCATION,
            weighted_points=round(100.0 * WEIGHT_LOCATION, 2),
            summary="Exact location",
        )

    job_cities = _extract_cities(job_loc_raw)
    cand_cities = _extract_cities(cand_loc_raw)
    same_city = any(
        jc == cc or jc in cc or cc in jc
        for jc in job_cities
        for cc in cand_cities
    )

    if job_is_hybrid:
        if same_city:
            return DimensionScore(
                raw_score=85.0,
                weight=WEIGHT_LOCATION,
                weighted_points=round(85.0 * WEIGHT_LOCATION, 2),
                summary="Hybrid (Same city)",
            )
        return DimensionScore(
            raw_score=40.0,
            weight=WEIGHT_LOCATION,
            weighted_points=round(40.0 * WEIGHT_LOCATION, 2),
            summary="Hybrid (Relocation required)",
        )

    if same_city:
        return DimensionScore(
            raw_score=90.0,
            weight=WEIGHT_LOCATION,
            weighted_points=round(90.0 * WEIGHT_LOCATION, 2),
            summary="Same city",
        )

    return DimensionScore(
        raw_score=25.0,
        weight=WEIGHT_LOCATION,
        weighted_points=round(25.0 * WEIGHT_LOCATION, 2),
        summary="Relocation required",
    )


def score_education(candidate: CandidateProfile, job: JobPosting) -> DimensionScore:
    """Score education and certification fit (5% weight)."""
    edu_req = (job.requirements.education_requirement if job.requirements else None) or ""
    desc_sample = job.description[:6000]
    combined = f"{edu_req} {desc_sample}"

    requires_phd = bool(_EDU_JOB_PHD_RE.search(combined))
    requires_masters = bool(_EDU_JOB_MASTERS_RE.search(combined))
    requires_bachelors = bool(_EDU_JOB_BACHELORS_RE.search(combined))

    if not (requires_phd or requires_masters or requires_bachelors):
        return DimensionScore(
            raw_score=100.0,
            weight=WEIGHT_EDUCATION,
            weighted_points=round(100.0 * WEIGHT_EDUCATION, 2),
            summary="No formal degree requirement stated",
        )

    if not candidate.education and not candidate.certifications:
        return DimensionScore(
            raw_score=30.0,
            weight=WEIGHT_EDUCATION,
            weighted_points=round(30.0 * WEIGHT_EDUCATION, 2),
            summary="Degree requirement stated; candidate education not verified",
            is_missing_data=True,
            warnings=["Job mentions a degree requirement, but candidate education history is empty."],
        )

    edu_text = " ".join(
        f"{e.degree or ''} {e.field_of_study or ''} {e.institution}" for e in candidate.education
    )
    has_phd = bool(_EDU_CAND_PHD_RE.search(edu_text))
    has_masters = bool(_EDU_CAND_MASTERS_RE.search(edu_text))
    has_bachelors = bool(_EDU_CAND_BACHELORS_RE.search(edu_text))

    if requires_phd and has_phd:
        raw = 100.0
    elif requires_masters and (has_masters or has_phd):
        raw = 100.0
    elif requires_bachelors and (has_bachelors or has_masters or has_phd):
        raw = 100.0
    elif candidate.education or candidate.certifications:
        raw = 65.0
    else:
        raw = 30.0

    summary = "Meets stated education/certification profile" if raw >= 90 else "Partial education/certification alignment"
    return DimensionScore(
        raw_score=raw,
        weight=WEIGHT_EDUCATION,
        weighted_points=round(raw * WEIGHT_EDUCATION, 2),
        summary=summary,
    )


class JobMatchingAgent:
    """Deterministic job-matching agent integrating CandidateProfile, JobPosting, and RapidFuzz."""

    scoring_version: str = SCORING_VERSION

    def match_job(self, candidate: CandidateProfile, job: JobPosting) -> JobMatch:
        """Compute deterministic score and traceable explanation for one candidate-job pair."""
        if candidate is None or not candidate.candidate_id:
            raise ValueError("A valid CandidateProfile with candidate_id is required.")
        if job is None or not job.job_id or not job.title:
            raise ValueError("A valid JobPosting with job_id and title is required.")

        skill_details = score_skills(candidate, job)
        exp_dim = score_experience(candidate, job)
        role_dim = score_role_relevance(candidate, job)
        loc_dim = score_location(candidate, job)
        edu_dim = score_education(candidate, job)

        dimensions = [
            skill_details.dimension,
            exp_dim,
            role_dim,
            loc_dim,
            edu_dim,
        ]
        total_score = round(
            min(max(sum(d.weighted_points for d in dimensions), 0.0), 100.0),
            2,
        )
        missing_dim_count = sum(1 for d in dimensions if d.is_missing_data)
        completeness = round(max(0.0, 1.0 - (missing_dim_count / len(dimensions))), 2)

        warnings: list[str] = []
        for dim in dimensions:
            warnings.extend(dim.warnings)
        if not candidate.is_verified:
            warnings.append("Candidate profile has not yet been confirmed/verified by the user.")
        if job.is_sample:
            warnings.append("Sample job listing (is_sample=True) — fictional fixture, not a live vacancy.")

        matched_all = [*skill_details.matched_required, *skill_details.matched_preferred]
        explanation_parts = [
            f"Overall deterministic fit: {total_score:.1f}% (data completeness {int(completeness * 100)}%).",
            f"Skills ({skill_details.dimension.raw_score:.0f}/100): {skill_details.dimension.summary}.",
            f"Matched: {', '.join(matched_all) if matched_all else 'None'}.",
            (
                f"Missing required: {', '.join(skill_details.missing_required)}."
                if skill_details.missing_required
                else "Missing required: None."
            ),
        ]
        if skill_details.related_skills:
            explanation_parts.append(
                f"Related (non-exact): {', '.join(skill_details.related_skills)}."
            )
        explanation_parts.extend(
            [
                f"Experience ({exp_dim.raw_score:.0f}/100): {exp_dim.summary}.",
                f"Role ({role_dim.raw_score:.0f}/100): {role_dim.summary}.",
                f"Location ({loc_dim.raw_score:.0f}/100): {loc_dim.summary}.",
                f"Education ({edu_dim.raw_score:.0f}/100): {edu_dim.summary}.",
                "Note: Score is a deterministic fit estimate, not a hiring probability.",
            ]
        )

        return JobMatch(
            candidate_id=candidate.candidate_id,
            job_id=job.job_id,
            score=total_score,
            matched_skills=matched_all,
            missing_skills=skill_details.missing_required,
            matched_required_skills=skill_details.matched_required,
            missing_required_skills=skill_details.missing_required,
            matched_preferred_skills=skill_details.matched_preferred,
            missing_preferred_skills=skill_details.missing_preferred,
            related_skills=skill_details.related_skills,
            experience_fit=exp_dim.summary,
            role_fit=role_dim.summary,
            location_fit=loc_dim.summary,
            education_fit=edu_dim.summary,
            dimension_scores={
                "skills": skill_details.dimension.weighted_points,
                "experience": exp_dim.weighted_points,
                "role": role_dim.weighted_points,
                "location": loc_dim.weighted_points,
                "education": edu_dim.weighted_points,
            },
            data_completeness=completeness,
            warnings=warnings,
            is_sample=job.is_sample,
            explanation=" ".join(explanation_parts),
            scoring_version=self.scoring_version,
        )

    def rank_and_filter(
        self,
        candidate: CandidateProfile,
        jobs: list[JobPosting],
        match_filter: MatchFilter | None = None,
    ) -> MatchBatchResult:
        """Score, filter, rank stably, and separate real jobs from sample fixtures."""
        if candidate is None or not candidate.candidate_id:
            raise ValueError("A valid CandidateProfile is required for matching.")

        flt = match_filter or MatchFilter()
        real_ranked: list[RankedJobMatch] = []
        sample_ranked: list[RankedJobMatch] = []

        role_q = flt.role_query.strip().lower()
        loc_q = flt.location_query.strip().lower()
        exp_q = flt.experience_query.strip().lower()

        for job in jobs:
            if role_q and role_q not in job.title.lower() and role_q not in job.description.lower():
                continue
            if loc_q and loc_q not in (job.location or "").lower():
                continue

            match = self.match_job(candidate, job)
            if match.score < flt.min_score:
                continue
            if exp_q and exp_q not in match.experience_fit.lower() and exp_q not in (job.experience_requirement or "").lower():
                continue

            pair = RankedJobMatch(job=job, match=match)
            if job.is_sample:
                if flt.include_sample:
                    sample_ranked.append(pair)
            else:
                real_ranked.append(pair)

        def _sort_key(item: RankedJobMatch) -> tuple[float, int, str, str]:
            return (
                -item.match.score,
                -len(item.match.matched_required_skills),
                item.job.title.lower(),
                item.job.job_id,
            )

        real_ranked.sort(key=_sort_key)
        sample_ranked.sort(key=_sort_key)

        logger.info(
            "Job matching completed: candidate=%s, real=%d, sample=%d, min_score=%.1f.",
            candidate.candidate_id,
            len(real_ranked),
            len(sample_ranked),
            flt.min_score,
        )
        return MatchBatchResult(
            real_matches=real_ranked,
            sample_matches=sample_ranked,
            scoring_version=self.scoring_version,
        )


def get_matches_storage_dir(settings: Settings | None = None) -> Path:
    active = settings or load_settings()
    out_dir = active.project_root / "data" / "match_results"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def save_match_results(
    batch: MatchBatchResult,
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> Path:
    """Persist ranked match results to local JSON prior to Phase 9 SQLite."""
    target_dir = storage_dir or get_matches_storage_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / "matches.json"
    atomic_write_text(out_path, batch.model_dump_json(indent=2))
    return out_path


def load_match_results(
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> MatchBatchResult | None:
    """Load persisted ranked match results from local JSON if present."""
    target_dir = storage_dir or get_matches_storage_dir(settings)
    in_path = target_dir / "matches.json"
    if not in_path.is_file():
        return None
    try:
        return MatchBatchResult.model_validate_json(in_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ValidationError):
        logger.warning("Failed to parse match results JSON; returning None.")
        return None
