"""Permitted job source adapters, HTML normalization, and fallback data."""

from __future__ import annotations

import hashlib
import html
import ipaddress
import logging
import re
import socket
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from schemas.job import JobPosting, JobRequirements, JobSource

logger = logging.getLogger("browserpilot.job_sources")

DEFAULT_TIMEOUT_SECONDS = 15.0
GREENHOUSE_API_BASE = "https://boards-api.greenhouse.io/v1/boards"
ARBEITNOW_API_URL = "https://www.arbeitnow.com/api/job-board-api"
ARBEITNOW_ATTRIBUTION = "Source: Arbeitnow (https://www.arbeitnow.com)"
LEVER_API_BASE = "https://api.lever.co/v0/postings"
REMOTIVE_API_URL = "https://remotive.com/api/remote-jobs"
REMOTIVE_ATTRIBUTION = "Source: Remotive (https://remotive.com)"
JOBICY_API_URL = "https://jobicy.com/api/v2/remote-jobs"
JOBICY_ATTRIBUTION = "Source: Jobicy (https://jobicy.com)"
HIMALAYAS_API_URL = "https://himalayas.app/jobs/api"
HIMALAYAS_ATTRIBUTION = "Source: Himalayas (https://himalayas.app)"

_BOARD_TOKEN_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
_TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "fbclid",
    "gclid",
}
_EXPERIENCE_RE = re.compile(
    r"\b(\d+(?:\s*[-–to]+\s*\d+)?\+?\s*(?:years?|yrs?)\s*(?:of\s+)?(?:experience)?)\b",
    re.IGNORECASE,
)
_KNOWN_SKILL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Python", re.compile(r"\bpython\b", re.IGNORECASE)),
    ("SQL", re.compile(r"\bsql\b", re.IGNORECASE)),
    ("PostgreSQL", re.compile(r"\bpostgres(?:ql)?\b", re.IGNORECASE)),
    ("MySQL", re.compile(r"\bmysql\b", re.IGNORECASE)),
    ("MongoDB", re.compile(r"\bmongodb\b", re.IGNORECASE)),
    ("Redis", re.compile(r"\bredis\b", re.IGNORECASE)),
    ("FastAPI", re.compile(r"\bfastapi\b", re.IGNORECASE)),
    ("Django", re.compile(r"\bdjango\b", re.IGNORECASE)),
    ("Flask", re.compile(r"\bflask\b", re.IGNORECASE)),
    ("Streamlit", re.compile(r"\bstreamlit\b", re.IGNORECASE)),
    ("Pydantic", re.compile(r"\bpydantic\b", re.IGNORECASE)),
    ("JavaScript", re.compile(r"\bjavascript\b", re.IGNORECASE)),
    ("TypeScript", re.compile(r"\btypescript\b", re.IGNORECASE)),
    ("React", re.compile(r"\breact(?:\.js)?\b", re.IGNORECASE)),
    ("Next.js", re.compile(r"\bnext\.?js\b", re.IGNORECASE)),
    ("Node.js", re.compile(r"\bnode(?:\.js)?\b", re.IGNORECASE)),
    ("Java", re.compile(r"\bjava\b", re.IGNORECASE)),
    ("Go", re.compile(r"\bgolang\b|\bgo\s+(?:programming|developer|engineer|backend|services?)\b", re.IGNORECASE)),
    ("Rust", re.compile(r"\brust\b", re.IGNORECASE)),
    ("C++", re.compile(r"(?<![a-z0-9])c\+\+(?![a-z0-9])", re.IGNORECASE)),
    ("Docker", re.compile(r"\bdocker\b", re.IGNORECASE)),
    ("Kubernetes", re.compile(r"\bkubernetes\b|\bk8s\b", re.IGNORECASE)),
    ("AWS", re.compile(r"\baws\b|\bamazon web services\b", re.IGNORECASE)),
    ("GCP", re.compile(r"\bgcp\b|\bgoogle cloud\b", re.IGNORECASE)),
    ("Azure", re.compile(r"\bazure\b", re.IGNORECASE)),
    ("CI/CD", re.compile(r"\bci\s*/?\s*cd\b", re.IGNORECASE)),
    ("Git", re.compile(r"\bgit\b", re.IGNORECASE)),
    ("REST API", re.compile(r"\brest(?:ful)?\s+apis?\b", re.IGNORECASE)),
    ("WebSockets", re.compile(r"\bwebsockets?\b", re.IGNORECASE)),
    ("GraphQL", re.compile(r"\bgraphql\b", re.IGNORECASE)),
    ("Playwright", re.compile(r"\bplaywright\b", re.IGNORECASE)),
    ("Pytest", re.compile(r"\bpytest\b", re.IGNORECASE)),
    ("Pandas", re.compile(r"\bpandas\b", re.IGNORECASE)),
    ("NumPy", re.compile(r"\bnumpy\b", re.IGNORECASE)),
    ("Scikit-learn", re.compile(r"\bscikit[\s-]?learn\b|\bsklearn\b", re.IGNORECASE)),
    ("PyTorch", re.compile(r"\bpytorch\b", re.IGNORECASE)),
    ("TensorFlow", re.compile(r"\btensorflow\b", re.IGNORECASE)),
    ("Keras", re.compile(r"\bkeras\b", re.IGNORECASE)),
    ("Machine Learning", re.compile(r"\bmachine learning\b|\bml\b", re.IGNORECASE)),
    ("Deep Learning", re.compile(r"\bdeep learning\b|\bneural networks?\b", re.IGNORECASE)),
    ("NLP", re.compile(r"\bnlp\b|\bnatural language processing\b", re.IGNORECASE)),
    ("Computer Vision", re.compile(r"\bcomputer vision\b", re.IGNORECASE)),
    ("LLMs", re.compile(r"\bllms?\b|\blarge language models?\b", re.IGNORECASE)),
    ("Generative AI", re.compile(r"\bgenerative ai\b|\bgen\s*ai\b", re.IGNORECASE)),
    ("Prompt Engineering", re.compile(r"\bprompt engineering\b", re.IGNORECASE)),
    ("Retrieval-Augmented Generation (RAG)", re.compile(r"\brag\b|\bretrieval[\s-]+augmented generation\b", re.IGNORECASE)),
    ("Vector Databases", re.compile(r"\bvector\s+(?:database|databases|db|store|search)\b", re.IGNORECASE)),
    ("Embeddings", re.compile(r"\bembeddings?\b", re.IGNORECASE)),
    ("AI Agents", re.compile(r"\bai agents?\b|\bagentic\b|\bmulti-agent\b", re.IGNORECASE)),
    ("LangChain", re.compile(r"\blangchain\b", re.IGNORECASE)),
    ("LangGraph", re.compile(r"\blanggraph\b", re.IGNORECASE)),
    ("Hugging Face", re.compile(r"\bhugging\s*face\b|\btransformers\b", re.IGNORECASE)),
    ("Fine-tuning", re.compile(r"\bfine[\s-]?tuning\b", re.IGNORECASE)),
    ("MLOps", re.compile(r"\bmlops\b|\bml\s+pipelines?\b", re.IGNORECASE)),
    ("Spark", re.compile(r"\b(?:apache\s+)?spark\b|\bpyspark\b", re.IGNORECASE)),
    ("Linux", re.compile(r"\blinux\b", re.IGNORECASE)),
    ("SciPy", re.compile(r"\bscipy\b", re.IGNORECASE)),
    ("Matplotlib", re.compile(r"\bmatplotlib\b", re.IGNORECASE)),
    ("OpenCV", re.compile(r"\bopencv\b", re.IGNORECASE)),
    ("XGBoost", re.compile(r"\bxgboost\b", re.IGNORECASE)),
    ("LightGBM", re.compile(r"\blightgbm\b", re.IGNORECASE)),
    ("Reinforcement Learning", re.compile(r"\breinforcement learning\b|\brlhf\b", re.IGNORECASE)),
    ("Evaluation", re.compile(r"\b(?:model|llm|eval(?:uation)?s?)\b.*\b(?:benchmark|metrics|eval)\b|\bevals?\b", re.IGNORECASE)),
    ("Guardrails", re.compile(r"\bguardrails?\b", re.IGNORECASE)),
    ("MCP", re.compile(r"\bmcp\b|\bmodel context protocol\b", re.IGNORECASE)),
    ("OpenAI", re.compile(r"\bopenai\b", re.IGNORECASE)),
    ("Gemini", re.compile(r"\b(?:google\s+)?gemini\b", re.IGNORECASE)),
    ("Claude API", re.compile(r"\b(?:anthropic|claude)\s+api\b", re.IGNORECASE)),
    ("vLLM", re.compile(r"\bvllm\b", re.IGNORECASE)),
    ("LoRA", re.compile(r"\bq?lora\b", re.IGNORECASE)),
    ("CUDA", re.compile(r"\bcuda\b", re.IGNORECASE)),
    ("Ray", re.compile(r"\bray\s+(?:cluster|serve|train|core|data)\b", re.IGNORECASE)),
    ("MLflow", re.compile(r"\bmlflow\b", re.IGNORECASE)),
    ("Weights & Biases", re.compile(r"\bweights\s*&\s*biases\b|\bwandb\b", re.IGNORECASE)),
    ("Airflow", re.compile(r"\b(?:apache\s+)?airflow\b", re.IGNORECASE)),
    ("Kafka", re.compile(r"\b(?:apache\s+)?kafka\b", re.IGNORECASE)),
    ("Terraform", re.compile(r"\bterraform\b", re.IGNORECASE)),
    ("SQLAlchemy", re.compile(r"\bsqlalchemy\b", re.IGNORECASE)),
    ("NoSQL", re.compile(r"\bnosql\b", re.IGNORECASE)),
    ("DynamoDB", re.compile(r"\bdynamodb\b", re.IGNORECASE)),
    ("Elasticsearch", re.compile(r"\belasticsearch\b", re.IGNORECASE)),
    ("pgvector", re.compile(r"\bpgvector\b", re.IGNORECASE)),
    ("FAISS", re.compile(r"\bfaiss\b", re.IGNORECASE)),
    ("Pinecone", re.compile(r"\bpinecone\b", re.IGNORECASE)),
    ("Chroma", re.compile(r"\bchromadb?\b", re.IGNORECASE)),
    ("Qdrant", re.compile(r"\bqdrant\b", re.IGNORECASE)),
    ("gRPC", re.compile(r"\bgrpc\b", re.IGNORECASE)),
    ("Microservices", re.compile(r"\bmicroservices?\b", re.IGNORECASE)),
    ("Distributed Systems", re.compile(r"\bdistributed systems?\b", re.IGNORECASE)),
    ("System Design", re.compile(r"\bsystem design\b", re.IGNORECASE)),
    ("Tailwind CSS", re.compile(r"\btailwind(?:\s*css)?\b", re.IGNORECASE)),
    ("C#", re.compile(r"(?<![a-z0-9])c#(?![a-z0-9])", re.IGNORECASE)),
    ("Scala", re.compile(r"\bscala\b", re.IGNORECASE)),
    ("Ruby", re.compile(r"\bruby\b", re.IGNORECASE)),
    ("Swift", re.compile(r"\bswift\b", re.IGNORECASE)),
    ("Kotlin", re.compile(r"\bkotlin\b", re.IGNORECASE)),
]

_NON_SKILL_BOARD_TAGS = {
    "remote",
    "hybrid",
    "onsite",
    "on-site",
    "full-time",
    "full time",
    "part-time",
    "part time",
    "freelance",
    "contract",
    "internship",
    "marketing",
    "online marketing",
    "engineering",
    "technology",
    "research",
    "product",
    "product & design",
    "product & engineering",
    "software development",
    "software engineering",
    "strategy & innovation",
    "strategic operations",
    "sales",
    "finance",
    "hr",
    "human resources",
    "customer service",
    "management",
    "operations",
    "design",
    "business",
    "analytics",
}

_PREFERRED_SECTION_RE = re.compile(
    r"(?:^|\n)\s*(?:#+\s*)?(?:nice[\s-]+to[\s-]+have|preferred(?:\s+qualifications|\s+skills|\s+experience)?|bonus(?:\s+points)?|desired(?:\s+qualifications|\s+skills)?|what\s+would\s+make\s+you\s+stand\s+out|good\s+to\s+have)\s*:?\s*(?:\n|$)",
    re.IGNORECASE,
)
_PREFERRED_LINE_RE = re.compile(
    r"\b(?:nice[\s-]+to[\s-]+have|preferred|bonus|is\s+a\s+plus|would\s+be\s+a\s+plus|optional)\b",
    re.IGNORECASE,
)
_YEARS_RANGE_EXTRACT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[-–to]+\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)",
    re.IGNORECASE,
)
_YEARS_SINGLE_EXTRACT_RE = re.compile(
    r"(?:minimum\s+(?:of\s+)?|at\s+least\s+)?(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\s*(?:of\s+)?(?:experience|relevant)?",
    re.IGNORECASE,
)
_EDU_PHD_RE = re.compile(r"\bph\.?d\.?\b|\bdoctorate\b", re.IGNORECASE)
_EDU_MASTERS_RE = re.compile(r"\bmaster'?s\b|\bm\.s\.c?\.?(?=\s|,|;|\)|/|$)|\bm\.sc\.?\b", re.IGNORECASE)
_EDU_BACHELORS_RE = re.compile(
    r"\bbachelor'?s\b|\bb\.s\.c?\.?(?=\s|,|;|\)|/|$)|\bb\.sc\.?\b|\bb\.tech\b|\bb\.e\.(?=\s|,|;|\)|/|$)|"
    r"\b(?:university|college|cs|computer\s+science|engineering)\s+degree\b|\bdegree\s+in\b",
    re.IGNORECASE,
)

_TECH_ROLE_QUERY_WORDS = {
    "engineer",
    "developer",
    "scientist",
    "architect",
    "programmer",
    "analyst",
    "researcher",
    "mlops",
    "devops",
    "sre",
    "intern",
    "internship",
}
_TECH_TITLE_WORDS = _TECH_ROLE_QUERY_WORDS | {"ai/ml", "ml", "software", "backend", "frontend", "fullstack", "full-stack", "data"}
_NON_TECH_TITLE_PHRASES = (
    "account executive",
    "sales",
    "recruiter",
    "recruiting",
    "talent acquisition",
    "financial controller",
    "accountant",
    "seo",
    "online marketing",
    "marketing manager",
    "growth manager",
    "legal counsel",
    "general counsel",
    "people partner",
    "payroll",
    "office manager",
    "executive assistant",
    "product manager",
    "program manager",
    "outcomes manager",
    "product designer",
    "designer",
    "strategist",
)

_GENERIC_ROLE_WORDS = {
    "engineer",
    "engineering",
    "developer",
    "manager",
    "lead",
    "senior",
    "sr",
    "junior",
    "jr",
    "intern",
    "internship",
    "specialist",
    "analyst",
    "architect",
    "associate",
    "staff",
    "principal",
    "head",
    "director",
}

_SEARCH_ABBREVIATION_EXPANSIONS: dict[str, list[str]] = {
    "ai": ["artificial intelligence", "generative ai", "genai", "applied ai", "llm", "llms", "ai/ml"],
    "ml": ["machine learning", "ai/ml", "mlops"],
    "dl": ["deep learning", "neural network"],
    "nlp": ["natural language processing"],
    "rag": ["retrieval augmented generation", "retrieval-augmented generation"],
    "cv": ["computer vision"],
    "swe": ["software engineer"],
    "qa": ["quality assurance"],
}


class SourceFetchResult(BaseModel):
    """Outcome of querying a single job source adapter."""

    source: JobSource
    source_label: str
    success: bool
    jobs: list[JobPosting] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error_message: str | None = None
    attribution_note: str | None = None
    fallback_to_manual: bool = False


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _fast_html_text(raw_html: str | None) -> str:
    """Fast regex HTML strip for pre-filtering before full BeautifulSoup normalization."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    return " ".join(_HTML_TAG_RE.sub(" ", unescaped).split())


def html_to_clean_text(raw_html: str | None) -> str:
    """Decode HTML entities and extract readable text using BeautifulSoup4."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    if "<" not in unescaped:
        lines = [" ".join(line.split()) for line in unescaped.splitlines()]
        return "\n".join(line for line in lines if line).strip()
    soup = BeautifulSoup(unescaped, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def canonicalize_url(raw_url: str | None) -> str | None:
    """Validate an HTTP(S) URL and strip common tracking query parameters."""
    if not raw_url or not raw_url.strip():
        return None
    candidate = raw_url.strip()
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    normalized_path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            normalized_path,
            "",
            urlencode(filtered_query),
            "",
        )
    )


def is_safe_public_url(raw_url: str, *, resolve_dns: bool = True) -> tuple[bool, str | None]:
    """Block SSRF targets: non-http(s), embedded creds, localhost, and private/link-local IPs."""
    parsed = urlparse(raw_url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False, "Only http:// and https:// public URLs are allowed."
    if parsed.username or parsed.password:
        return False, "URLs containing embedded credentials are not allowed."

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL hostname is missing."
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localhost")):
        return False, "Local or internal hostnames are not permitted."

    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return False, "Private, loopback, or link-local IP addresses are not permitted."
        return True, None
    except ValueError:
        pass

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except OSError:
            return False, f"Could not resolve hostname '{host}'."
        for info in infos:
            addr_raw = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(addr_raw.split("%")[0])
            except ValueError:
                continue
            if (
                resolved_ip.is_private
                or resolved_ip.is_loopback
                or resolved_ip.is_link_local
                or resolved_ip.is_multicast
                or resolved_ip.is_reserved
                or resolved_ip.is_unspecified
            ):
                return False, "URL resolves to a restricted private or loopback IP address."

    return True, None


def _split_required_preferred_text(description: str) -> tuple[str, str]:
    """Split description into required/core text and preferred/nice-to-have text."""
    if not description:
        return "", ""
    section_match = _PREFERRED_SECTION_RE.search(description)
    if section_match:
        req_text = description[: section_match.start()]
        pref_text = description[section_match.start() :]
        return req_text, pref_text

    req_lines: list[str] = []
    pref_lines: list[str] = []
    for line in description.splitlines():
        if _PREFERRED_LINE_RE.search(line):
            pref_lines.append(line)
        else:
            req_lines.append(line)
    return "\n".join(req_lines), "\n".join(pref_lines)


def _filter_seed_skills(seed_skills: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in seed_skills or []:
        tok = raw.strip()
        low = tok.lower()
        if not tok or low in _NON_SKILL_BOARD_TAGS or low in seen:
            continue
        seen.add(low)
        cleaned.append(tok)
    return cleaned


def extract_deterministic_requirements(
    description: str,
    seed_skills: list[str] | None = None,
) -> JobRequirements:
    """Extract deterministic required/preferred skills, years, and education without calling Gemini."""
    req_skills: list[str] = _filter_seed_skills(seed_skills)
    req_seen = {s.lower() for s in req_skills}
    pref_skills: list[str] = []
    pref_seen: set[str] = set()

    req_text, pref_text = _split_required_preferred_text(description)

    for label, pattern in _KNOWN_SKILL_PATTERNS:
        in_req = bool(pattern.search(req_text))
        in_pref = bool(pref_text and pattern.search(pref_text))
        if in_req:
            if label.lower() not in req_seen:
                req_skills.append(label)
                req_seen.add(label.lower())
        elif in_pref:
            if label.lower() not in req_seen and label.lower() not in pref_seen:
                pref_skills.append(label)
                pref_seen.add(label.lower())

    exp_match = _EXPERIENCE_RE.search(description)
    experience_req = exp_match.group(1).strip() if exp_match else None

    min_years: float | None = None
    range_m = _YEARS_RANGE_EXTRACT_RE.search(description)
    if range_m:
        cand_years = float(range_m.group(1))
        if 0.0 <= cand_years <= 25.0:
            min_years = cand_years
    if min_years is None:
        for single_m in _YEARS_SINGLE_EXTRACT_RE.finditer(description):
            cand_years = float(single_m.group(1))
            if 0.0 <= cand_years <= 25.0:
                min_years = cand_years
                break

    edu_req: str | None = None
    if _EDU_PHD_RE.search(description):
        edu_req = "PhD"
    elif _EDU_MASTERS_RE.search(description):
        edu_req = "Master's"
    elif _EDU_BACHELORS_RE.search(description):
        edu_req = "Bachelor's"

    return JobRequirements(
        required_skills=req_skills,
        preferred_skills=pref_skills,
        experience_requirement=experience_req,
        min_years_experience=min_years,
        education_requirement=edu_req,
    )


@lru_cache(maxsize=512)
def _boundary_pattern(cleaned: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(cleaned)}(?![a-z0-9])", re.IGNORECASE)


def _contains_boundary_term(haystack: str, term: str) -> bool:
    cleaned = term.strip().lower()
    if not cleaned:
        return False
    return bool(_boundary_pattern(cleaned).search(haystack))


def _is_non_tech_title_mismatch(phrase_tokens: list[str], job_title_lower: str) -> bool:
    """Reject non-technical business roles when the user explicitly queried for a technical role."""
    phrase_set = set(phrase_tokens)
    wants_tech = bool(phrase_set & _TECH_ROLE_QUERY_WORDS)
    if not wants_tech:
        return False
    # If the user explicitly searched for sales/marketing/etc., allow it
    if any(p in " ".join(phrase_tokens) for p in _NON_TECH_TITLE_PHRASES):
        return False
    title_words = set(re.findall(r"[a-z0-9/+-]+", job_title_lower))
    has_tech_title = bool(title_words & _TECH_TITLE_WORDS)
    has_non_tech_phrase = any(p in job_title_lower for p in _NON_TECH_TITLE_PHRASES)
    return has_non_tech_phrase and not has_tech_title


def _matches_phrase(
    phrase: str,
    *,
    job_title_lower: str,
    title_and_skills: str,
    full_haystack: str,
) -> bool:
    """Match a search phrase accurately against title/skills and full job text."""
    tokens = [t for t in re.split(r"\s+", phrase) if t]
    if not tokens:
        return False
    if _is_non_tech_title_mismatch(tokens, job_title_lower):
        return False

    if _contains_boundary_term(full_haystack, phrase):
        return True

    if len(tokens) == 1:
        tok = tokens[0]
        variants = [tok, *_SEARCH_ABBREVIATION_EXPANSIONS.get(tok, [])]
        return any(_contains_boundary_term(full_haystack, v) for v in variants)

    # Expand multi-word phrase with first-token abbreviation expansions (e.g. "ml engineer" -> "machine learning engineer")
    first_tok = tokens[0]
    rest_phrase = " ".join(tokens[1:])
    for expanded_first in _SEARCH_ABBREVIATION_EXPANSIONS.get(first_tok, []):
        if _contains_boundary_term(full_haystack, f"{expanded_first} {rest_phrase}"):
            return True

    specific_tokens = [t for t in tokens if t not in _GENERIC_ROLE_WORDS]
    # 1) Specific domain terms directly in the job title or explicit skill tags
    for tok in specific_tokens or tokens:
        variants = [tok, *_SEARCH_ABBREVIATION_EXPANSIONS.get(tok, [])]
        if any(_contains_boundary_term(title_and_skills, v) for v in variants):
            return True

    # 2) If multiple specific domain tokens exist (e.g. "backend python"), require all of them in description
    if len(specific_tokens) >= 2:
        for tok in specific_tokens:
            variants = [tok, *_SEARCH_ABBREVIATION_EXPANSIONS.get(tok, [])]
            if not any(_contains_boundary_term(full_haystack, v) for v in variants):
                return False
        return True
    return False


_INDIA_LOCATION_MARKERS = (
    "india",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "mumbai",
    "navi mumbai",
    "thane",
    "delhi",
    "new delhi",
    "ncr",
    "gurgaon",
    "gurugram",
    "noida",
    "greater noida",
    "chennai",
    "kolkata",
    "ahmedabad",
    "kochi",
    "cochin",
    "jaipur",
    "indore",
    "chandigarh",
    "thiruvananthapuram",
    "trivandrum",
    "coimbatore",
    "vadodara",
    "nagpur",
    "bhubaneswar",
    "karnataka",
    "maharashtra",
    "telangana",
    "tamil nadu",
    "uttar pradesh",
    "haryana",
    "kerala",
    "west bengal",
    "gujarat",
    "rajasthan",
)
_WORLDWIDE_REMOTE_MARKERS = ("worldwide", "anywhere", "global", "apac", "asia-pacific", "asia pacific", "all regions")
_NON_INDIA_REGION_LOCKS = (
    "us only",
    "usa only",
    "united states",
    "north america",
    "uk only",
    "united kingdom",
    "europe only",
    "eu only",
    "emea",
    "latam",
    "canada only",
    "germany",
    "berlin",
    "munich",
    "france",
    "london",
    "australia only",
)
_CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "bengaluru": ("bengaluru", "bangalore"),
    "bangalore": ("bangalore", "bengaluru"),
    "gurugram": ("gurugram", "gurgaon"),
    "gurgaon": ("gurgaon", "gurugram"),
    "delhi": ("delhi", "new delhi", "ncr", "gurgaon", "gurugram", "noida"),
    "new delhi": ("new delhi", "delhi", "ncr"),
    "mumbai": ("mumbai", "navi mumbai", "thane"),
}


_INDIA_LOCATION_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(m) for m in _INDIA_LOCATION_MARKERS)
    + r")\b",
    re.IGNORECASE,
)


def location_matches_filter(query_location: str, job_location: str | None, description: str = "") -> bool:
    """Match job locations accurately, expanding 'India' to Indian tech hubs and India-eligible remote roles."""
    loc = (query_location or "").strip().lower()
    if not loc or loc in {"location", "any", "all", "anywhere"}:
        return True

    job_loc = (job_location or "").strip().lower()
    desc_lower = (description or "").lower()

    if loc == "remote":
        return "remote" in job_loc or "remote" in desc_lower or "distributed" in job_loc or "anywhere" in job_loc

    if loc == "india":
        if _INDIA_LOCATION_RE.search(job_loc):
            return True
        if any(marker in job_loc for marker in _WORLDWIDE_REMOTE_MARKERS):
            if not any(lock in job_loc for lock in _NON_INDIA_REGION_LOCKS):
                return True
        return False

    if loc in _CITY_ALIASES:
        return any(alias in job_loc for alias in _CITY_ALIASES[loc])

    return loc in job_loc


_SENIOR_TITLE_RE = re.compile(
    r"\b(?:senior|sr\.?|lead|staff|principal|architect|manager|director|vp|avp|dgm|gm|head\s+of|chief|distinguished|"
    r"am/m|(?:sde|swe|engineer|developer|scientist|analyst)[\s-]*(?:2|3|4|5|ii|iii|iv)\b|"
    r"sde[\s-]?2|sde[\s-]?3|sde[\s-]?ii|sde[\s-]?iii|swe[\s-]?ii|swe[\s-]?iii|level\s*[2345]|l[3456]|ii|iii|iv)\b",
    re.IGNORECASE,
)
_RANGE_YEARS_RE = re.compile(
    r"(?<![\$,₹\d.\-–—])(\d{1,2})\s*(?:\+|years?|yrs?)?\s*(?:-|–|—|\bto\b)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_SINGLE_YEARS_EXP_RE = re.compile(
    r"(?:(?<![\$,₹\d.\-–—])(\d{1,2})\s*(?:\+|\s+plus)\s*(?:years?|yrs?)\b"
    r"|\b(?:minimum(?:\s+of)?|min\.?|at\s+least|requires?|requiring)\s+(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b"
    r"|(?<![\$,₹\d.\-–—])(\d{1,2})\s*\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:[a-z/&,-]+\s+){0,4}"
    r"(?:experience|exp\.?|working|building|developing|designing|industry|software|engineering|professional|relevant|hands-on|hands\s+on)\b)",
    re.IGNORECASE,
)
_NON_EXPERIENCE_CONTEXT_RE = re.compile(
    r"(?:per\s+year|/\s*year|per\s+annum|annually|\byears?\s+(?:old|ago|in\s+business|of\s+innovation|history|warranty)\b)",
    re.IGNORECASE,
)
_FRESHER_ENTRY_RE = re.compile(
    r"\b(?:fresher|freshers|entry[\s-]?level|new\s+grad|graduate|trainee|intern|internship|junior|jr\.?|"
    r"associate|sde[\s-]?1|sde[\s-]?i|software\s+engineer\s+i\b|engineer\s+i\b|developer\s+i\b|"
    r"0\s*(?:-|–|\bto\b)\s*[12]\s*\+?\s*(?:years?|yrs?)|[01]\+?\s*(?:year|yr))\b",
    re.IGNORECASE,
)
_EXP_LEVEL_PATTERNS: dict[str, re.Pattern[str]] = {
    "internship": re.compile(r"\b(?:intern|internship|co-op|trainee|apprentice)\b", re.IGNORECASE),
    "entry / junior": _FRESHER_ENTRY_RE,
    "mid-level": re.compile(
        r"\b(?:mid[\s-]?level|intermediate|[234]\+\s*(?:years?|yrs?)|[23]\s*(?:-|–|\bto\b)\s*[45]\s*(?:years?|yrs?))\b",
        re.IGNORECASE,
    ),
    "senior": re.compile(
        r"\b(?:senior|sr\.?|lead|staff|principal|[56789]\+\s*(?:years?|yrs?)|10\+\s*(?:years?|yrs?))\b",
        re.IGNORECASE,
    ),
}


def extract_experience_years_bounds(text: str) -> tuple[float | None, float | None]:
    """Extract (min_years, max_years) from full job description text without false salary/date matches."""
    if not text:
        return None, None

    min_found: list[float] = []
    max_found: list[float] = []

    for m in _RANGE_YEARS_RE.finditer(text):
        snippet = text[max(0, m.start() - 12) : m.end() + 30]
        if _NON_EXPERIENCE_CONTEXT_RE.search(snippet):
            continue
        lo, hi = float(m.group(1)), float(m.group(2))
        if 0.0 <= lo <= hi <= 30.0:
            min_found.append(lo)
            max_found.append(hi)

    for m in _SINGLE_YEARS_EXP_RE.finditer(text):
        snippet = text[max(0, m.start() - 12) : m.end() + 30]
        if _NON_EXPERIENCE_CONTEXT_RE.search(snippet):
            continue
        raw_num = m.group(1) or m.group(2) or m.group(3)
        if raw_num is not None:
            val = float(raw_num)
            if 0.0 <= val <= 30.0:
                min_found.append(val)

    return (max(min_found) if min_found else None, max(max_found) if max_found else None)


def _matches_experience_filter(job: JobPosting, experience_level: str) -> bool:
    exp = experience_level.strip().lower()
    if not exp or exp == "any":
        return True

    title = job.title or ""
    full_text = f"{title}\n{job.experience_requirement or ''}\n{job.description}"

    if exp in {"fresher / entry-level (0-2 yrs)", "fresher / entry-level", "fresher", "entry / junior"}:
        if _SENIOR_TITLE_RE.search(title):
            return False
        min_yrs, max_yrs = extract_experience_years_bounds(full_text)
        if min_yrs is not None and min_yrs >= 2.0:
            return False
        if max_yrs is not None and max_yrs > 2.5:
            return False
        if exp == "entry / junior":
            return bool(_FRESHER_ENTRY_RE.search(full_text))
        return True

    if exp == "internship":
        if _SENIOR_TITLE_RE.search(title):
            return False
        min_yrs, max_yrs = extract_experience_years_bounds(full_text)
        if min_yrs is not None and min_yrs >= 2.0:
            return False
        return bool(_EXP_LEVEL_PATTERNS["internship"].search(full_text))

    pattern = _EXP_LEVEL_PATTERNS.get(exp)
    if pattern is not None:
        return bool(pattern.search(full_text))
    return _contains_boundary_term(full_text.lower(), exp)


def matches_search_filters(
    job: JobPosting,
    *,
    keywords: str = "",
    location: str = "",
    experience_level: str = "",
) -> bool:
    """Filter normalized jobs client-side by boundary-aware keywords, location, and experience level."""
    kw = keywords.strip().lower()
    if kw:
        job_title_lower = job.title.lower()
        title_and_skills = " ".join(
            [
                job.title,
                " ".join(job.required_skills),
                " ".join(job.preferred_skills),
            ]
        ).lower()
        full_haystack = " ".join(
            [
                title_and_skills,
                job.company or "",
                job.description,
            ]
        ).lower()
        phrases = [p.strip() for p in re.split(r"[,;/|]+", kw) if p.strip()]
        if not any(
            _matches_phrase(
                phrase,
                job_title_lower=job_title_lower,
                title_and_skills=title_and_skills,
                full_haystack=full_haystack,
            )
            for phrase in phrases
        ):
            return False

    if not location_matches_filter(location, job.location, job.description):
        return False

    if not _matches_experience_filter(job, experience_level):
        return False

    return True


def _format_board_company(token: str, meta_name: str | None = None) -> str:
    if meta_name and meta_name.strip():
        return meta_name.strip()
    return token.replace("-", " ").replace("_", " ").strip().title()


class GreenhouseJobSource:
    """Adapter for the public Greenhouse Job Board API (configured board tokens only)."""

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client

    def fetch_board(
        self,
        board_token: str,
        *,
        keywords: str = "",
        location: str = "",
        experience_level: str = "",
    ) -> SourceFetchResult:
        token = board_token.strip()
        if not _BOARD_TOKEN_RE.match(token):
            msg = f"Invalid Greenhouse board token '{board_token}'."
            logger.warning("Greenhouse source skipped invalid token '%s'.", token)
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token or 'invalid'})",
                success=False,
                error_message=msg,
            )

        url = f"{GREENHOUSE_API_BASE}/{token}/jobs"
        params = {"content": "true"}

        try:
            if self._injected_client is not None:
                response = self._injected_client.get(url, params=params, timeout=self._timeout)
            else:
                with httpx.Client(timeout=self._timeout, follow_redirects=True) as client:
                    response = client.get(url, params=params)
        except httpx.TimeoutException:
            logger.warning("Greenhouse request timed out for board '%s'.", token)
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token})",
                success=False,
                error_message=f"Greenhouse request timed out for board '{token}'.",
            )
        except httpx.RequestError as exc:
            logger.warning("Greenhouse network error for board '%s': %s", token, type(exc).__name__)
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token})",
                success=False,
                error_message=f"Network error contacting Greenhouse for '{token}'.",
            )

        if response.status_code == 404:
            logger.warning("Greenhouse board '%s' returned 404.", token)
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token})",
                success=False,
                error_message=f"Greenhouse board '{token}' was not found (HTTP 404).",
            )
        if response.status_code == 429:
            logger.warning("Greenhouse board '%s' rate-limited (429).", token)
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token})",
                success=False,
                error_message=f"Greenhouse rate limit exceeded for '{token}' (HTTP 429).",
            )
        if response.status_code >= 400:
            logger.warning("Greenhouse board '%s' returned HTTP %d.", token, response.status_code)
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token})",
                success=False,
                error_message=f"Greenhouse API error for '{token}' (HTTP {response.status_code}).",
            )

        try:
            payload = response.json()
        except ValueError:
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token})",
                success=False,
                error_message=f"Greenhouse returned invalid JSON for board '{token}'.",
            )

        raw_jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(raw_jobs, list):
            return SourceFetchResult(
                source=JobSource.GREENHOUSE,
                source_label=f"Greenhouse ({token})",
                success=False,
                error_message=f"Unexpected Greenhouse payload structure for '{token}'.",
            )

        warnings: list[str] = []
        jobs: list[JobPosting] = []
        company_name = _format_board_company(token, payload.get("name"))

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            title = (item.get("title") or "").strip()
            if not raw_id or not title:
                continue

            raw_location = item.get("location")
            loc_name = (
                (raw_location.get("name") or "").strip()
                if isinstance(raw_location, dict)
                else None
            ) or None

            if location.strip() and not location_matches_filter(location, loc_name, ""):
                continue

            raw_content = item.get("content")
            fast_desc = _fast_html_text(raw_content) or title
            raw_url = item.get("absolute_url")
            valid_url = canonicalize_url(raw_url)
            if raw_url and not valid_url:
                warnings.append(f"Ignored invalid job_url on Greenhouse item {raw_id}.")

            posting = JobPosting(
                job_id=f"greenhouse:{token}:{raw_id}",
                title=title,
                company=company_name,
                location=loc_name,
                description=fast_desc,
                job_url=valid_url,
                source=JobSource.GREENHOUSE,
                is_sample=False,
            )
            if matches_search_filters(
                posting,
                keywords=keywords,
                location=location,
                experience_level=experience_level,
            ):
                desc_text = html_to_clean_text(raw_content) or title
                reqs = extract_deterministic_requirements(desc_text)
                posting = posting.model_copy(
                    update={
                        "description": desc_text,
                        "required_skills": reqs.required_skills,
                        "preferred_skills": reqs.preferred_skills,
                        "experience_requirement": reqs.experience_requirement,
                        "requirements": reqs,
                    }
                )
                jobs.append(posting)

        logger.info("Greenhouse (%s): status=success, count=%d.", token, len(jobs))
        return SourceFetchResult(
            source=JobSource.GREENHOUSE,
            source_label=f"Greenhouse ({token})",
            success=True,
            jobs=jobs,
            warnings=warnings,
            attribution_note=f"Source: Greenhouse Public Board ({token})",
        )


class ArbeitnowJobSource:
    """Adapter for Arbeitnow's documented public job board API."""

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
        api_url: str = ARBEITNOW_API_URL,
    ) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client
        self._api_url = api_url

    def fetch_jobs(
        self,
        *,
        keywords: str = "",
        location: str = "",
        experience_level: str = "",
        max_pages: int = 2,
    ) -> SourceFetchResult:
        capped_pages = max(1, min(max_pages, 10))
        all_jobs: list[JobPosting] = []
        warnings: list[str] = []

        for page in range(1, capped_pages + 1):
            params = {"page": page}
            try:
                if self._injected_client is not None:
                    response = self._injected_client.get(
                        self._api_url, params=params, timeout=self._timeout
                    )
                else:
                    with httpx.Client(timeout=self._timeout, follow_redirects=True) as client:
                        response = client.get(self._api_url, params=params)
            except httpx.TimeoutException:
                logger.warning("Arbeitnow request timed out on page %d.", page)
                if all_jobs:
                    warnings.append(f"Arbeitnow timed out on page {page}; returning partial results.")
                    break
                return SourceFetchResult(
                    source=JobSource.ARBEITNOW,
                    source_label="Arbeitnow",
                    success=False,
                    error_message="Arbeitnow request timed out.",
                    attribution_note=ARBEITNOW_ATTRIBUTION,
                )
            except httpx.RequestError as exc:
                logger.warning("Arbeitnow network error on page %d: %s", page, type(exc).__name__)
                if all_jobs:
                    warnings.append("Arbeitnow network error on later page; returning partial results.")
                    break
                return SourceFetchResult(
                    source=JobSource.ARBEITNOW,
                    source_label="Arbeitnow",
                    success=False,
                    error_message="Network error contacting Arbeitnow API.",
                    attribution_note=ARBEITNOW_ATTRIBUTION,
                )

            if response.status_code == 429:
                logger.warning("Arbeitnow rate-limited (429) on page %d.", page)
                if all_jobs:
                    warnings.append("Arbeitnow rate limit reached; returning collected pages.")
                    break
                return SourceFetchResult(
                    source=JobSource.ARBEITNOW,
                    source_label="Arbeitnow",
                    success=False,
                    error_message="Arbeitnow rate limit exceeded (HTTP 429).",
                    attribution_note=ARBEITNOW_ATTRIBUTION,
                )
            if response.status_code >= 400:
                logger.warning("Arbeitnow returned HTTP %d on page %d.", response.status_code, page)
                if all_jobs:
                    warnings.append(f"Arbeitnow returned HTTP {response.status_code} on page {page}.")
                    break
                return SourceFetchResult(
                    source=JobSource.ARBEITNOW,
                    source_label="Arbeitnow",
                    success=False,
                    error_message=f"Arbeitnow API error (HTTP {response.status_code}).",
                    attribution_note=ARBEITNOW_ATTRIBUTION,
                )

            try:
                payload = response.json()
            except ValueError:
                if all_jobs:
                    warnings.append("Arbeitnow returned invalid JSON on later page.")
                    break
                return SourceFetchResult(
                    source=JobSource.ARBEITNOW,
                    source_label="Arbeitnow",
                    success=False,
                    error_message="Arbeitnow returned invalid JSON.",
                    attribution_note=ARBEITNOW_ATTRIBUTION,
                )

            items = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                return SourceFetchResult(
                    source=JobSource.ARBEITNOW,
                    source_label="Arbeitnow",
                    success=False,
                    error_message="Unexpected Arbeitnow API response format.",
                    attribution_note=ARBEITNOW_ATTRIBUTION,
                )

            if not items:
                break

            for item in items:
                if not isinstance(item, dict):
                    continue
                slug = str(item.get("slug") or "").strip()
                title = str(item.get("title") or "").strip()
                if not title:
                    continue
                if not slug:
                    slug = hashlib.sha256(f"{title}:{item.get('company_name','')}".encode()).hexdigest()[:12]

                company = (str(item.get("company_name") or "").strip()) or None
                raw_loc = (str(item.get("location") or "").strip()) or None
                is_remote = bool(item.get("remote"))
                if is_remote and raw_loc and "remote" not in raw_loc.lower():
                    loc_str: str | None = f"{raw_loc} (Remote)"
                elif is_remote and not raw_loc:
                    loc_str = "Remote"
                else:
                    loc_str = raw_loc

                if location.strip() and not location_matches_filter(location, loc_str, ""):
                    continue

                raw_desc = item.get("description")
                fast_desc = _fast_html_text(raw_desc) or title
                raw_tags = item.get("tags") if isinstance(item.get("tags"), list) else []
                tags = [str(t).strip() for t in raw_tags if str(t).strip()]

                raw_url = item.get("url")
                valid_url = canonicalize_url(raw_url)
                if raw_url and not valid_url:
                    warnings.append(f"Ignored invalid job_url on Arbeitnow listing '{slug}'.")

                retrieved_at = datetime.now(timezone.utc)
                raw_ts = item.get("created_at")
                if isinstance(raw_ts, (int, float)) and raw_ts > 0:
                    try:
                        retrieved_at = datetime.fromtimestamp(raw_ts, tz=timezone.utc)
                    except (OverflowError, OSError, ValueError):
                        pass

                posting = JobPosting(
                    job_id=f"arbeitnow:{slug}",
                    title=title,
                    company=company,
                    location=loc_str,
                    description=fast_desc,
                    required_skills=tags,
                    job_url=valid_url,
                    source=JobSource.ARBEITNOW,
                    retrieved_at=retrieved_at,
                    is_sample=False,
                )
                if matches_search_filters(
                    posting,
                    keywords=keywords,
                    location=location,
                    experience_level=experience_level,
                ):
                    desc_text = html_to_clean_text(raw_desc) or title
                    reqs = extract_deterministic_requirements(desc_text, seed_skills=tags)
                    posting = posting.model_copy(
                        update={
                            "description": desc_text,
                            "required_skills": reqs.required_skills,
                            "preferred_skills": reqs.preferred_skills,
                            "experience_requirement": reqs.experience_requirement,
                            "requirements": reqs,
                        }
                    )
                    all_jobs.append(posting)

            links = payload.get("links") if isinstance(payload.get("links"), dict) else {}
            if links and not links.get("next"):
                break

        logger.info("Arbeitnow: status=success, count=%d.", len(all_jobs))
        return SourceFetchResult(
            source=JobSource.ARBEITNOW,
            source_label="Arbeitnow",
            success=True,
            jobs=all_jobs,
            warnings=warnings,
            attribution_note=ARBEITNOW_ATTRIBUTION,
        )


def _fetch_json_payload(
    *,
    url: str,
    params: dict[str, Any] | None,
    timeout_seconds: float,
    injected_client: httpx.Client | None,
    source: JobSource,
    source_label: str,
    attribution_note: str | None = None,
) -> tuple[Any | None, SourceFetchResult | None]:
    """Perform a guarded HTTP GET and decode JSON, returning (payload, error_result)."""
    headers = {"User-Agent": "JobPilot-AI/2.0 (Job Discovery)"}
    try:
        if injected_client is not None:
            response = injected_client.get(url, params=params, headers=headers, timeout=timeout_seconds)
        else:
            with httpx.Client(timeout=timeout_seconds, follow_redirects=True) as client:
                response = client.get(url, params=params, headers=headers)
    except httpx.TimeoutException:
        logger.warning("%s request timed out.", source_label)
        return None, SourceFetchResult(
            source=source,
            source_label=source_label,
            success=False,
            error_message=f"{source_label} request timed out.",
            attribution_note=attribution_note,
        )
    except httpx.RequestError as exc:
        logger.warning("%s network error: %s", source_label, type(exc).__name__)
        return None, SourceFetchResult(
            source=source,
            source_label=source_label,
            success=False,
            error_message=f"Network error contacting {source_label}.",
            attribution_note=attribution_note,
        )

    if response.status_code == 404:
        return None, SourceFetchResult(
            source=source,
            source_label=source_label,
            success=False,
            error_message=f"{source_label} endpoint or board was not found (HTTP 404).",
            attribution_note=attribution_note,
        )
    if response.status_code == 429:
        return None, SourceFetchResult(
            source=source,
            source_label=source_label,
            success=False,
            error_message=f"{source_label} rate limit exceeded (HTTP 429).",
            attribution_note=attribution_note,
        )
    if response.status_code >= 400:
        return None, SourceFetchResult(
            source=source,
            source_label=source_label,
            success=False,
            error_message=f"{source_label} API error (HTTP {response.status_code}).",
            attribution_note=attribution_note,
        )

    try:
        return response.json(), None
    except ValueError:
        return None, SourceFetchResult(
            source=source,
            source_label=source_label,
            success=False,
            error_message=f"{source_label} returned invalid JSON.",
            attribution_note=attribution_note,
        )


class LeverJobSource:
    """Adapter for the public Lever Postings API (configured company board tokens)."""

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client

    def fetch_board(
        self,
        board_token: str,
        *,
        keywords: str = "",
        location: str = "",
        experience_level: str = "",
    ) -> SourceFetchResult:
        token = board_token.strip()
        label = f"Lever ({token or 'invalid'})"
        if not _BOARD_TOKEN_RE.match(token):
            return SourceFetchResult(
                source=JobSource.LEVER,
                source_label=label,
                success=False,
                error_message=f"Invalid Lever board token '{board_token}'.",
            )

        payload, err = _fetch_json_payload(
            url=f"{LEVER_API_BASE}/{token}",
            params={"mode": "json"},
            timeout_seconds=self._timeout,
            injected_client=self._injected_client,
            source=JobSource.LEVER,
            source_label=label,
            attribution_note=f"Source: Lever Public Board ({token})",
        )
        if err is not None:
            return err
        if not isinstance(payload, list):
            return SourceFetchResult(
                source=JobSource.LEVER,
                source_label=label,
                success=False,
                error_message=f"Unexpected Lever payload structure for '{token}'.",
            )

        company_name = _format_board_company(token)
        warnings: list[str] = []
        jobs: list[JobPosting] = []

        for item in payload:
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or "").strip()
            title = str(item.get("text") or "").strip()
            if not raw_id or not title:
                continue

            cats = item.get("categories") if isinstance(item.get("categories"), dict) else {}
            loc_parts = [str(cats.get("location") or "").strip()]
            workplace = str(item.get("workplaceType") or "").strip().lower()
            if workplace == "remote" and loc_parts[0] and "remote" not in loc_parts[0].lower():
                loc_str: str | None = f"{loc_parts[0]} (Remote)"
            elif workplace == "remote" and not loc_parts[0]:
                loc_str = "Remote"
            else:
                loc_str = loc_parts[0] or None

            if location.strip() and not location_matches_filter(location, loc_str, ""):
                continue

            plain_parts = [
                str(item.get("descriptionPlain") or "").strip(),
                *[
                    f"{lst.get('text', '')}: {html_to_clean_text(lst.get('content', ''))}"
                    for lst in (item.get("lists") or [])
                    if isinstance(lst, dict)
                ],
                str(item.get("additionalPlain") or "").strip(),
            ]
            desc_text = "\n".join(p for p in plain_parts if p).strip()
            if not desc_text:
                desc_text = html_to_clean_text(item.get("description")) or title

            commitment = str(cats.get("commitment") or "").strip()
            if commitment and commitment.lower() not in desc_text.lower():
                desc_text = f"Employment Type: {commitment}\n{desc_text}"

            raw_url = item.get("hostedUrl") or item.get("applyUrl")
            valid_url = canonicalize_url(raw_url)
            if raw_url and not valid_url:
                warnings.append(f"Ignored invalid job_url on Lever item {raw_id}.")

            retrieved_at = datetime.now(timezone.utc)
            created_ms = item.get("createdAt")
            if isinstance(created_ms, (int, float)) and created_ms > 0:
                try:
                    retrieved_at = datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc)
                except (OverflowError, OSError, ValueError):
                    pass

            reqs = extract_deterministic_requirements(desc_text)
            posting = JobPosting(
                job_id=f"lever:{token}:{raw_id}",
                title=title,
                company=company_name,
                location=loc_str,
                description=desc_text,
                required_skills=reqs.required_skills,
                preferred_skills=reqs.preferred_skills,
                experience_requirement=reqs.experience_requirement,
                requirements=reqs,
                job_url=valid_url,
                source=JobSource.LEVER,
                retrieved_at=retrieved_at,
                is_sample=False,
            )
            if matches_search_filters(
                posting,
                keywords=keywords,
                location=location,
                experience_level=experience_level,
            ):
                jobs.append(posting)

        logger.info("Lever (%s): status=success, count=%d.", token, len(jobs))
        return SourceFetchResult(
            source=JobSource.LEVER,
            source_label=label,
            success=True,
            jobs=jobs,
            warnings=warnings,
            attribution_note=f"Source: Lever Public Board ({token})",
        )


class RemotiveJobSource:
    """Adapter for Remotive's public remote jobs API."""

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
        api_url: str = REMOTIVE_API_URL,
    ) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client
        self._api_url = api_url

    def fetch_jobs(
        self,
        *,
        keywords: str = "",
        location: str = "",
        experience_level: str = "",
        limit: int | None = None,
    ) -> SourceFetchResult:
        params: dict[str, Any] | None = {"limit": max(10, min(limit, 500))} if limit is not None else None
        payload, err = _fetch_json_payload(
            url=self._api_url,
            params=params,
            timeout_seconds=self._timeout,
            injected_client=self._injected_client,
            source=JobSource.REMOTIVE,
            source_label="Remotive",
            attribution_note=REMOTIVE_ATTRIBUTION,
        )
        if err is not None:
            return err

        raw_jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(raw_jobs, list):
            return SourceFetchResult(
                source=JobSource.REMOTIVE,
                source_label="Remotive",
                success=False,
                error_message="Unexpected Remotive API response format.",
                attribution_note=REMOTIVE_ATTRIBUTION,
            )

        jobs: list[JobPosting] = []
        warnings: list[str] = []

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            title = str(item.get("title") or "").strip()
            if not raw_id or not title:
                continue

            company = str(item.get("company_name") or "").strip() or None
            loc_str = str(item.get("candidate_required_location") or "Worldwide").strip() or "Worldwide"
            if location.strip() and not location_matches_filter(location, loc_str, ""):
                continue

            raw_desc = item.get("description")
            fast_desc = _fast_html_text(raw_desc) or title
            raw_tags = item.get("tags") if isinstance(item.get("tags"), list) else []
            tags = [str(t).strip() for t in raw_tags if str(t).strip()]

            raw_url = item.get("url")
            valid_url = canonicalize_url(raw_url)
            if raw_url and not valid_url:
                warnings.append(f"Ignored invalid job_url on Remotive item {raw_id}.")

            posting = JobPosting(
                job_id=f"remotive:{raw_id}",
                title=title,
                company=company,
                location=loc_str,
                description=fast_desc,
                required_skills=tags,
                job_url=valid_url,
                source=JobSource.REMOTIVE,
                is_sample=False,
            )
            if matches_search_filters(
                posting,
                keywords=keywords,
                location=location,
                experience_level=experience_level,
            ):
                desc_text = html_to_clean_text(raw_desc) or title
                reqs = extract_deterministic_requirements(desc_text, seed_skills=tags)
                posting = posting.model_copy(
                    update={
                        "description": desc_text,
                        "required_skills": reqs.required_skills,
                        "preferred_skills": reqs.preferred_skills,
                        "experience_requirement": reqs.experience_requirement,
                        "requirements": reqs,
                    }
                )
                jobs.append(posting)

        logger.info("Remotive: status=success, count=%d.", len(jobs))
        return SourceFetchResult(
            source=JobSource.REMOTIVE,
            source_label="Remotive",
            success=True,
            jobs=jobs,
            warnings=warnings,
            attribution_note=REMOTIVE_ATTRIBUTION,
        )


class JobicyJobSource:
    """Adapter for Jobicy's public remote jobs API (supports India/APAC geo filtering)."""

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
        api_url: str = JOBICY_API_URL,
    ) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client
        self._api_url = api_url

    def fetch_jobs(
        self,
        *,
        keywords: str = "",
        location: str = "",
        experience_level: str = "",
        count: int = 50,
    ) -> SourceFetchResult:
        params: dict[str, Any] = {"count": max(10, min(count, 50))}
        loc_lower = location.strip().lower()
        if loc_lower in {"india", "bengaluru", "bangalore", "hyderabad", "mumbai", "pune", "delhi", "noida", "gurugram", "chennai"}:
            params["geo"] = "india"

        payload, err = _fetch_json_payload(
            url=self._api_url,
            params=params,
            timeout_seconds=self._timeout,
            injected_client=self._injected_client,
            source=JobSource.JOBICY,
            source_label="Jobicy",
            attribution_note=JOBICY_ATTRIBUTION,
        )
        if err is not None:
            return err

        raw_jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(raw_jobs, list):
            return SourceFetchResult(
                source=JobSource.JOBICY,
                source_label="Jobicy",
                success=False,
                error_message="Unexpected Jobicy API response format.",
                attribution_note=JOBICY_ATTRIBUTION,
            )

        jobs: list[JobPosting] = []
        warnings: list[str] = []

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            title = html.unescape(str(item.get("jobTitle") or "").strip())
            if not raw_id or not title:
                continue

            company = html.unescape(str(item.get("companyName") or "").strip()) or None
            loc_str = str(item.get("jobGeo") or "Remote").strip() or "Remote"
            if location.strip() and not location_matches_filter(location, loc_str, ""):
                continue

            job_level = str(item.get("jobLevel") or "").strip()
            raw_desc = item.get("jobDescription") or item.get("jobExcerpt")
            fast_desc = _fast_html_text(raw_desc) or title
            if job_level and job_level.lower() != "any":
                fast_desc = f"Seniority Level: {job_level}\n{fast_desc}"

            raw_url = item.get("url")
            valid_url = canonicalize_url(raw_url)
            if raw_url and not valid_url:
                warnings.append(f"Ignored invalid job_url on Jobicy item {raw_id}.")

            posting = JobPosting(
                job_id=f"jobicy:{raw_id}",
                title=title,
                company=company,
                location=loc_str,
                description=fast_desc,
                job_url=valid_url,
                source=JobSource.JOBICY,
                is_sample=False,
            )
            if matches_search_filters(
                posting,
                keywords=keywords,
                location=location,
                experience_level=experience_level,
            ):
                desc_text = html_to_clean_text(raw_desc) or title
                if job_level and job_level.lower() != "any":
                    desc_text = f"Seniority Level: {job_level}\n{desc_text}"
                reqs = extract_deterministic_requirements(desc_text)
                posting = posting.model_copy(
                    update={
                        "description": desc_text,
                        "required_skills": reqs.required_skills,
                        "preferred_skills": reqs.preferred_skills,
                        "experience_requirement": reqs.experience_requirement,
                        "requirements": reqs,
                    }
                )
                jobs.append(posting)

        logger.info("Jobicy: status=success, count=%d.", len(jobs))
        return SourceFetchResult(
            source=JobSource.JOBICY,
            source_label="Jobicy",
            success=True,
            jobs=jobs,
            warnings=warnings,
            attribution_note=JOBICY_ATTRIBUTION,
        )


class HimalayasJobSource:
    """Adapter for Himalayas' public remote jobs API with seniority and location tags."""

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
        api_url: str = HIMALAYAS_API_URL,
    ) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client
        self._api_url = api_url

    def fetch_jobs(
        self,
        *,
        keywords: str = "",
        location: str = "",
        experience_level: str = "",
        limit: int = 50,
    ) -> SourceFetchResult:
        payload, err = _fetch_json_payload(
            url=self._api_url,
            params={"limit": max(10, min(limit, 50))},
            timeout_seconds=self._timeout,
            injected_client=self._injected_client,
            source=JobSource.HIMALAYAS,
            source_label="Himalayas",
            attribution_note=HIMALAYAS_ATTRIBUTION,
        )
        if err is not None:
            return err

        raw_jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(raw_jobs, list):
            return SourceFetchResult(
                source=JobSource.HIMALAYAS,
                source_label="Himalayas",
                success=False,
                error_message="Unexpected Himalayas API response format.",
                attribution_note=HIMALAYAS_ATTRIBUTION,
            )

        jobs: list[JobPosting] = []
        warnings: list[str] = []

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            raw_guid = str(item.get("guid") or "").strip()
            digest = hashlib.sha256((raw_guid or f"{title}:{item.get('companyName', '')}").encode()).hexdigest()[:12]

            company = str(item.get("companyName") or "").strip() or None
            loc_restrictions = item.get("locationRestrictions") if isinstance(item.get("locationRestrictions"), list) else []
            loc_str = ", ".join(str(x).strip() for x in loc_restrictions if str(x).strip()) or "Worldwide (Remote)"

            if location.strip() and not location_matches_filter(location, loc_str, ""):
                continue

            seniority_list = item.get("seniority") if isinstance(item.get("seniority"), list) else []
            seniority_str = ", ".join(str(s).strip() for s in seniority_list if str(s).strip())
            raw_desc = item.get("description") or item.get("excerpt")
            fast_desc = _fast_html_text(raw_desc) or title
            if seniority_str:
                fast_desc = f"Seniority: {seniority_str}\n{fast_desc}"

            raw_url = item.get("applicationLink") or item.get("guid")
            valid_url = canonicalize_url(raw_url)
            if raw_url and not valid_url:
                warnings.append(f"Ignored invalid job_url on Himalayas item '{digest}'.")

            posting = JobPosting(
                job_id=f"himalayas:{digest}",
                title=title,
                company=company,
                location=loc_str,
                description=fast_desc,
                job_url=valid_url,
                source=JobSource.HIMALAYAS,
                is_sample=False,
            )
            if matches_search_filters(
                posting,
                keywords=keywords,
                location=location,
                experience_level=experience_level,
            ):
                desc_text = html_to_clean_text(raw_desc) or title
                if seniority_str:
                    desc_text = f"Seniority: {seniority_str}\n{desc_text}"
                reqs = extract_deterministic_requirements(desc_text)
                posting = posting.model_copy(
                    update={
                        "description": desc_text,
                        "required_skills": reqs.required_skills,
                        "preferred_skills": reqs.preferred_skills,
                        "experience_requirement": reqs.experience_requirement,
                        "requirements": reqs,
                    }
                )
                jobs.append(posting)

        logger.info("Himalayas: status=success, count=%d.", len(jobs))
        return SourceFetchResult(
            source=JobSource.HIMALAYAS,
            source_label="Himalayas",
            success=True,
            jobs=jobs,
            warnings=warnings,
            attribution_note=HIMALAYAS_ATTRIBUTION,
        )


class ManualJobSource:
    """Adapter for pasted job descriptions and permitted public job URL fetching."""

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client

    def fetch_public_url(self, job_url: str) -> tuple[str | None, str | None, str | None]:
        """Fetch publicly accessible HTML job text safely (SSRF-guarded, bounded redirects)."""
        clean_url = canonicalize_url(job_url)
        if not clean_url:
            return None, None, "Invalid URL. Provide a valid http:// or https:// job posting URL."

        is_live = self._injected_client is None
        safe_ok, safe_err = is_safe_public_url(clean_url, resolve_dns=is_live)
        if not safe_ok:
            return None, None, safe_err

        max_bytes = 2 * 1024 * 1024
        current_url = clean_url
        try:
            if self._injected_client is not None:
                response = self._injected_client.get(current_url, timeout=self._timeout)
            else:
                with httpx.Client(timeout=self._timeout, follow_redirects=False) as client:
                    response = None
                    for _ in range(4):
                        resp = client.get(
                            current_url,
                            headers={"User-Agent": "JobPilot-AI/2.0 (User-Initiated Job Reader)"},
                        )
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            loc = resp.headers.get("location")
                            if not loc:
                                return None, None, "Redirect missing target location."
                            next_url = canonicalize_url(urljoin(current_url, loc))
                            if not next_url:
                                return None, None, "Redirect target is not a valid HTTP(S) URL."
                            ok_redir, redir_err = is_safe_public_url(next_url, resolve_dns=True)
                            if not ok_redir:
                                return None, None, redir_err
                            current_url = next_url
                            continue
                        response = resp
                        break
                    if response is None:
                        return None, None, "Too many redirects while fetching job URL."
        except httpx.TimeoutException:
            return None, None, "Timed out while fetching job URL. Paste the job description manually."
        except httpx.RequestError:
            return None, None, "Network error fetching job URL. Paste the job description manually."

        if len(response.content or b"") > max_bytes:
            return None, None, "Job page exceeded 2 MB safety limit. Paste the job description manually."

        if response.status_code in {401, 403, 429}:
            return (
                None,
                None,
                f"Access blocked or restricted (HTTP {response.status_code}). Paste the job description manually.",
            )
        if response.status_code >= 400:
            return (
                None,
                None,
                f"Could not fetch URL (HTTP {response.status_code}). Paste the job description manually.",
            )

        content_type = (response.headers.get("content-type") or "").lower()
        if content_type and "html" not in content_type and "text" not in content_type:
            return (
                None,
                None,
                "URL did not return readable HTML/text. Paste the job description manually.",
            )

        raw_html = response.text or ""
        lower_html = raw_html.lower()
        if any(
            marker in lower_html
            for marker in ("captcha", "verify you are human", "cf-turnstile", "enable javascript to run")
        ):
            return (
                None,
                None,
                "Page appears gated or requires interactive verification. Paste the job description manually.",
            )

        soup = BeautifulSoup(raw_html, "html.parser")
        extracted_title = None
        h1 = soup.find("h1")
        if h1 and h1.get_text(strip=True):
            extracted_title = " ".join(h1.get_text(" ", strip=True).split())
        elif soup.title and soup.title.string:
            extracted_title = " ".join(soup.title.string.split())

        clean_text = html_to_clean_text(raw_html)
        if len(clean_text) < 40:
            return (
                extracted_title,
                None,
                "Insufficient readable text extracted from URL. Paste the job description manually.",
            )

        return extracted_title, clean_text, None

    def create_manual_job(
        self,
        *,
        title: str = "",
        description: str = "",
        company: str | None = None,
        location: str | None = None,
        job_url: str | None = None,
        fetch_from_url: bool = False,
    ) -> SourceFetchResult:
        """Create a normalized `JobPosting` from pasted text and/or a public URL."""
        raw_url = (job_url or "").strip()
        valid_url: str | None = None
        if raw_url:
            valid_url = canonicalize_url(raw_url)
            if not valid_url:
                return SourceFetchResult(
                    source=JobSource.MANUAL,
                    source_label="Manual Input",
                    success=False,
                    error_message="Invalid job URL. Enter an http:// or https:// URL or leave it blank.",
                    fallback_to_manual=True,
                )

        resolved_title = title.strip()
        resolved_desc = description.strip()

        if fetch_from_url and valid_url and not resolved_desc:
            fetched_title, fetched_desc, fetch_err = self.fetch_public_url(valid_url)
            if fetch_err or not fetched_desc:
                return SourceFetchResult(
                    source=JobSource.MANUAL,
                    source_label="Manual Input",
                    success=False,
                    error_message=fetch_err or "Could not extract job description from URL.",
                    fallback_to_manual=True,
                )
            resolved_desc = fetched_desc
            if not resolved_title and fetched_title:
                resolved_title = fetched_title

        if not resolved_title:
            return SourceFetchResult(
                source=JobSource.MANUAL,
                source_label="Manual Input",
                success=False,
                error_message="Job title is required for manual job entry.",
                fallback_to_manual=True,
            )
        if not resolved_desc:
            return SourceFetchResult(
                source=JobSource.MANUAL,
                source_label="Manual Input",
                success=False,
                error_message="Job description is required (paste text or fetch a public URL).",
                fallback_to_manual=True,
            )

        digest_src = valid_url or f"{resolved_title}|{company or ''}|{resolved_desc[:200]}"
        digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:12]
        reqs = extract_deterministic_requirements(resolved_desc)

        posting = JobPosting(
            job_id=f"manual:{digest}",
            title=resolved_title,
            company=(company or "").strip() or None,
            location=(location or "").strip() or None,
            description=resolved_desc,
            required_skills=reqs.required_skills,
            preferred_skills=reqs.preferred_skills,
            experience_requirement=reqs.experience_requirement,
            requirements=reqs,
            job_url=valid_url,
            source=JobSource.MANUAL,
            is_sample=False,
        )
        logger.info("Manual job created: id=%s.", posting.job_id)
        return SourceFetchResult(
            source=JobSource.MANUAL,
            source_label="Manual Input",
            success=True,
            jobs=[posting],
            attribution_note="Source: User-provided manual job entry",
        )


class SampleJobSource:
    """Clearly labelled fictional sample jobs for local testing and demo fallback."""

    _SAMPLE_FIXTURES: list[dict[str, Any]] = [
        {
            "job_id": "sample:py-backend-01",
            "title": "[SAMPLE] Backend Python Engineer",
            "company": "ExampleCloud Systems (Sample)",
            "location": "Remote",
            "description": (
                "Sample listing for local testing only. Build backend microservices using Python, "
                "FastAPI, PostgreSQL, Docker, and pytest. Requires 2+ years of Python backend experience."
            ),
            "required_skills": ["Python", "FastAPI", "PostgreSQL", "Docker", "Pytest"],
            "preferred_skills": ["AWS", "REST API"],
            "experience_requirement": "2+ years",
            "job_url": "https://example.com/sample-jobs/py-backend-01",
        },
        {
            "job_id": "sample:data-eng-02",
            "title": "[SAMPLE] Junior Data & Automation Engineer",
            "company": "DemoAnalytics Labs (Sample)",
            "location": "Austin, TX (Hybrid)",
            "description": (
                "Sample listing for local testing only. Develop Python ETL scripts, SQL data pipelines, "
                "and Pandas reporting workflows. 1+ years experience or strong project portfolio."
            ),
            "required_skills": ["Python", "SQL", "Pandas", "Git"],
            "preferred_skills": ["Docker", "Linux"],
            "experience_requirement": "1+ years",
            "job_url": "https://example.com/sample-jobs/data-eng-02",
        },
        {
            "job_id": "sample:qa-auto-03",
            "title": "[SAMPLE] QA Automation Engineer (Playwright)",
            "company": "TestBench Software (Sample)",
            "location": "New York, NY",
            "description": (
                "Sample listing for local testing only. Design reliable end-to-end test suites using "
                "Python, Playwright, pytest, and REST API validation."
            ),
            "required_skills": ["Python", "Playwright", "Pytest", "REST API"],
            "preferred_skills": ["Docker", "Git"],
            "experience_requirement": "2+ years",
            "job_url": "https://example.com/sample-jobs/qa-auto-03",
        },
    ]

    def fetch_sample_jobs(
        self,
        *,
        keywords: str = "",
        location: str = "",
        experience_level: str = "",
    ) -> SourceFetchResult:
        jobs: list[JobPosting] = []
        for row in self._SAMPLE_FIXTURES:
            reqs = JobRequirements(
                required_skills=list(row["required_skills"]),
                preferred_skills=list(row["preferred_skills"]),
                experience_requirement=row["experience_requirement"],
            )
            posting = JobPosting(
                job_id=row["job_id"],
                title=row["title"],
                company=row["company"],
                location=row["location"],
                description=row["description"],
                required_skills=reqs.required_skills,
                preferred_skills=reqs.preferred_skills,
                experience_requirement=reqs.experience_requirement,
                requirements=reqs,
                job_url=row["job_url"],
                source=JobSource.SAMPLE,
                is_sample=True,
            )
            if matches_search_filters(
                posting,
                keywords=keywords,
                location=location,
                experience_level=experience_level,
            ):
                jobs.append(posting)

        logger.info("SampleJobSource: status=success, count=%d.", len(jobs))
        return SourceFetchResult(
            source=JobSource.SAMPLE,
            source_label="Sample Data (Demo Only)",
            success=True,
            jobs=jobs,
            attribution_note="Fictional sample listings (is_sample=True) for local testing only.",
        )
