# JobPilot AI (v2.0)

**JobPilot AI** is a local-first, human-in-the-loop job application copilot with a modern **Vite + React** guided workflow UI, a **Starlette + Uvicorn** REST API backend, a **Streamlit** fallback console, deterministic multi-agent orchestration, multi-source job discovery, and strict approval & cleanup controls.

It guides a candidate cleanly through 4 steps: **1. Upload & Verify Resume → 2. Discover & Match Jobs → 3. Tailor & Approve Documents → 4. Submit & Track Applications**, while keeping all facts grounded, requiring explicit human sign-off before any submission, and automatically cleaning ephemeral session data on close.

---

## Core Capabilities

- **Fact-Grounded Resume Parsing (`PyMuPDF` + `python-docx` + Gemini + Local Fallback):**
  Extracts structured `CandidateProfile` data (skills, education, experience, projects) while flagging scanned PDFs as `OCR_REQUIRED` and refusing to invent unverified dates or credentials. If Gemini returns `503 UNAVAILABLE` or hits quota/timeout, `services/gemini_service.py` rotates through fallback Gemini models (`gemini-2.5-flash-lite`, `gemini-2.0-flash`, `gemini-2.0-flash-lite`) and seamlessly falls back to `services/local_fallback.py` so the workflow keeps running.
- **Multi-Source Job Discovery & India / Fresher Filtering:**
  Aggregates permitted, public postings across **6 sources** with per-source fault isolation and 3-tier deduplication:
  - **Greenhouse** & **Lever** company boards (with India/remote-friendly board presets)
  - **Arbeitnow**, **Remotive**, **Jobicy**, and **Himalayas** public job APIs
  - **Manual URL / JD Paste** (with SSRF validation) and clearly tagged `[SAMPLE]` fixtures
  - Supports location filtering (India-first, city/country normalization) and strict **Fresher / Entry-Level (`0–2 yrs`)** filtering (`extract_experience_years_bounds`) that excludes mid/senior roles such as `2–12 years` or `5+ years`.
- **Deterministic Explainable Matching (`RapidFuzz`):**
  Computes transparent weighted match scores (**Skills 50%**, **Experience 20%**, **Role Relevance 15%**, **Location 10%**, **Education 5%**), keeping real postings strictly separated from sample fixtures.
- **Tailored Document Generation & Version Hashing (`python-docx`):**
  Drafts ATS-friendly tailored `.docx` resumes and cover letters with grounding checks against verified candidate facts, SHA-256 content versioning, and automatic approval invalidation whenever drafts are edited.
- **Human-in-the-Loop Safety & Approval Gates:**
  Enforces a verified candidate profile (`is_verified=True`), backend version-bound `ApprovalRecord` (`workflow_id`, `candidate_id`, `job_id`, `document_id`, `content_version`), and a final `SubmissionConfirmation` immediately before Official API / permitted Playwright / Manual Handoff execution.
- **Automatic Privacy Cleanup on Close (`services/cleanup_service.py`):**
  Clears uploaded resumes, intermediate JSON stores, generated drafts, and resets SQLite session state on server startup/shutdown and browser tab unload (`navigator.sendBeacon` → `/api/session/cleanup`), keeping `.env` and configuration intact.

---

## System Architecture

```mermaid
flowchart TB
    User["Candidate Browser"]

    subgraph Frontend["Presentation Layer"]
        ReactUI["Vite + React 19 SPA<br/>(frontend-react/: Step 1 → Step 4)"]
        StreamlitUI["Streamlit 7-Page UI<br/>(app.py + frontend/)"]
    end

    subgraph API["API & Session Layer"]
        StarletteAPI["Starlette + Uvicorn REST API<br/>(api_server.py)<br/>/api/resume, /api/jobs, /api/matches,<br/>/api/documents, /api/applications, /api/session/cleanup"]
        Cleanup["Auto-Cleanup Service<br/>(services/cleanup_service.py)<br/>Lifespan + Unload Beacon + Explicit Reset"]
    end

    subgraph Orchestration["Deterministic Orchestration"]
        Workflow["WorkflowOrchestrator<br/>(orchestrator/workflow.py)<br/>State Transitions, Retries & Guards"]
        Approval["ApprovalService<br/>(services/approval_service.py)<br/>Version-Bound Sign-Off & Invalidation"]
    end

    subgraph Agents["Specialist Agents (agents/)"]
        A1["ResumeAnalyzerAgent<br/>(PyMuPDF / DOCX + Gemini)"]
        A2["JobResearchAgent<br/>(6 Sources + Dedup + India/Fresher Filter)"]
        A3["JobMatchingAgent<br/>(50/20/15/10/5 + RapidFuzz)"]
        A4["DocumentGenerationAgent<br/>(python-docx + Fact Grounding)"]
        A5["ApplicationSubmissionAgent<br/>(API / Playwright / Manual Handoff)"]
    end

    subgraph Resilience["AI & Fallback Services (services/)"]
        Gemini["GeminiService<br/>(503 Retry & Model Rotation)"]
        Fallback["LocalFallback<br/>(Deterministic Offline Parser & Drafter)"]
    end

    subgraph Storage["Local-First Persistence"]
        SQLite["SQLite WAL DB<br/>(services/database.py, services/application_tracker.py)"]
        Files["Local JSON & Files<br/>(data/ & storage/)"]
    end

    User --> ReactUI
    User --> StreamlitUI
    ReactUI -->|HTTP /api/* + sendBeacon| StarletteAPI
    StarletteAPI --> Cleanup
    StarletteAPI --> Workflow
    StreamlitUI --> Workflow
    Workflow --> Approval
    Workflow --> A1 & A2 & A3 & A4 & A5
    A1 & A4 --> Gemini
    Gemini -.->|503 / Quota / Offline| Fallback
    Workflow --> SQLite & Files
    A5 --> SQLite
```

### Key Architectural Layers

1. **Frontend (`frontend-react/` & `frontend/`):**
   - **Primary UI (`frontend-react/`):** Clean 4-step React 19 + TypeScript + Tailwind CSS v4 wizard (`Step1Resume.tsx`, `Step2Jobs.tsx`, `Step3Documents.tsx`, `Step4Apply.tsx`) with step progress locking (`StepperHeader.tsx`), instant client/server experience & India filtering, inline `.docx` downloads, Demo Mode toggle, and automatic close-time cleanup via `sendBeacon`.
   - **Legacy/Admin UI (`app.py`, `frontend/`):** 7-page Streamlit interface sharing the exact same backend agents, orchestrator, and SQLite tracker.
2. **REST API (`api_server.py`):**
   Exposes `/api/health`, `/api/state`, `/api/session/cleanup`, `/api/resume/upload`, `/api/profile/confirm`, `/api/jobs/search`, `/api/jobs/manual`, `/api/matches/compute`, `/api/documents/{generate,edit,approve,download}`, `/api/applications`, `/api/applications/submit`, and `/api/demo/*`, and can also serve the compiled SPA from `frontend-react/dist/`.
3. **Orchestrator & Contracts (`orchestrator/workflow.py`, `schemas/`):**
   Strict Pydantic v2 data models (`candidate.py`, `job.py`, `matching.py`, `application.py`, `workflow.py`) and validated workflow stage transitions (`COLLECT_INPUT` → `ANALYZE_RESUME` → `REVIEW_CANDIDATE` → `RESEARCH_JOBS` → `MATCH_JOBS` → `AWAIT_JOB_SELECTION` → `PENDING_HUMAN_APPROVAL` → `APPROVED` → `READY_TO_SUBMIT` → `SUBMISSION_OR_MANUAL_HANDOFF` → `TRACK_APPLICATION` → `COMPLETED`).
4. **Resilience & Safety (`services/`):**
   SSRF checks for manual job URLs, contained output paths, redacted logs (`config/settings.py`), 503 multi-model fallback (`services/gemini_service.py` + `services/local_fallback.py`), stale-document invalidation (`services/document_service.py`), duplicate/unknown submission blocks (`services/application_tracker.py`), and runtime cleanup (`services/cleanup_service.py`).

---

## Repository Structure

```text
├── api_server.py                  # Starlette + Uvicorn REST API & lifespan auto-cleanup
├── app.py                         # Streamlit entrypoint (secondary UI & diagnostics)
├── config/
│   └── settings.py                # Env loading, secret redaction, atomic writes, path guards
├── schemas/                       # Pydantic v2 domain & workflow contracts
│   ├── candidate.py
│   ├── job.py
│   ├── matching.py
│   ├── application.py
│   └── workflow.py
├── agents/                        # Single-responsibility workflow agents
│   ├── resume_analyzer.py
│   ├── job_research.py
│   ├── job_matcher.py
│   ├── document_generator.py
│   └── application_submitter.py
├── orchestrator/
│   └── workflow.py                # Deterministic workflow state machine
├── services/                      # Parsers, AI wrapper, job adapters, DB, approval, cleanup
│   ├── gemini_service.py          # Gemini client with 503 retry & fallback model chain
│   ├── local_fallback.py          # Deterministic resume & document fallback when AI is busy
│   ├── resume_parser.py           # PDF (PyMuPDF) & DOCX parsing + OCR detection
│   ├── job_sources.py             # Greenhouse, Lever, Arbeitnow, Remotive, Jobicy, Himalayas, Manual
│   ├── document_service.py        # DOCX generation, SHA-256 versioning, stale checks
│   ├── approval_service.py        # Backend approval & submission validation gate
│   ├── database.py                # SQLite schema & WAL connection manager
│   ├── application_tracker.py     # Application & audit history CRUD
│   ├── cleanup_service.py         # Session workspace reset & startup/exit wipe
│   └── demo_service.py            # Isolated offline demo dataset under data/demo/
├── frontend-react/                # Primary Vite + React 19 + TypeScript + Tailwind v4 SPA
│   ├── src/App.tsx
│   ├── src/api.ts
│   ├── src/types.ts
│   └── src/components/            # StepperHeader, Step1Resume, Step2Jobs, Step3Documents, Step4Apply
├── frontend/                      # Streamlit multi-page UI components
├── tests/                         # Automated pytest suite (unit, integration, E2E, API tests)
└── docs/                          # Detailed technical & operational documentation
```

---

## Quick Start

### 1. Backend Setup (Python 3.11+)

```powershell
# Create & activate virtual environment from repository root
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Install Python dependencies & Playwright Chromium
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium

# Configure local environment (optional for Demo Mode; required for live Gemini)
Copy-Item .env.example .env
# Edit .env to set GEMINI_API_KEY and GEMINI_MODEL (e.g. gemini-2.5-flash)
```

### 2. Run the Primary Vite + React App (Recommended)

Open two terminals from the repository root:

```powershell
# Terminal 1 — Start the Python REST API (http://127.0.0.1:8000)
.\.venv\Scripts\uvicorn.exe api_server:app --host 127.0.0.1 --port 8000

# Terminal 2 — Start the Vite React Frontend (http://127.0.0.1:5173)
cd frontend-react
npm install
npm run dev -- --host 127.0.0.1 --port 5173
```

Then open **http://127.0.0.1:5173** in your browser.

> **Production / Single-Port Mode:** Build `frontend-react` once (`npm run build`), then start only `uvicorn api_server:app --host 127.0.0.1 --port 8000` — Starlette automatically serves `frontend-react/dist/` on `http://127.0.0.1:8000`.

### 3. Optional: Run the Streamlit UI or Offline Demo

```powershell
.\.venv\Scripts\streamlit.exe run app.py
```

No API key is required for **Demo Mode** — click **Load Demo** in the React header (or on the Streamlit Dashboard) to walk through the complete pipeline with isolated fictional data under `data/demo/`.

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Documentation Index

- [Architecture](docs/ARCHITECTURE.md) — Module layout, state machine, REST endpoints, persistence, and safety gates.
- [Setup Guide](docs/SETUP.md) — Environment setup, `.env` configuration, and startup commands.
- [User Guide](docs/USER_GUIDE.md) — Detailed feature walkthrough.
- [Demo Guide](docs/DEMO_GUIDE.md) — Repeatable offline end-to-end demonstration and safe reset.
- [Security Controls](docs/SECURITY.md) — SSRF guards, path containment, secret redaction, and approval gates.
- [Testing & Verification](docs/TESTING.md) — Automated test suite commands and observed results.
- [Known Limitations](docs/LIMITATIONS.md) — MVP boundaries, live board rate limits, and terms constraints.
