# JobPilot AI — Technical Architecture

This document describes the implemented module layout, REST API surface, Pydantic v2 data contracts, deterministic workflow state machine, AI fallback & cleanup layers, persistence schema, and backend safety gates.

---

## 1. Repository Layout

```text
├── api_server.py                  # Starlette + Uvicorn REST API & Vite SPA static mount
├── app.py                         # Unified Streamlit entrypoint & Settings/API Status
├── config/settings.py             # Env loading, secret-safe summary, log redaction, atomic writes
├── schemas/                       # Pydantic v2 data contracts
│   ├── candidate.py               # CandidateProfile, EducationItem, ExperienceItem, ProjectItem
│   ├── job.py                     # JobPosting (Job), JobRequirements, JobSource
│   ├── matching.py                # JobMatch
│   ├── application.py             # ApprovalRecord, ApprovalStatus, ApplicationStatus, SubmissionStatus, GeneratedDocuments
│   └── workflow.py                # WorkflowState, WorkflowStage, WorkflowRunStatus
├── services/
│   ├── gemini_service.py          # google-genai wrapper, Pydantic structured output, 503 retry/model rotation
│   ├── local_fallback.py          # Deterministic resume extraction & doc drafting fallback when Gemini is busy
│   ├── resume_parser.py           # PyMuPDF PDF & python-docx DOCX parsing + OCR_REQUIRED check
│   ├── job_sources.py             # Greenhouse, Lever, Arbeitnow, Remotive, Jobicy, Himalayas, Manual (SSRF), Sample
│   ├── document_service.py        # Fingerprinting, content versioning, DOCX rendering, stale checks
│   ├── approval_service.py        # Backend approval recording, invalidation, and submission gate
│   ├── database.py                # sqlite3 schema v1, WAL mode, FK enforcement, transactions
│   ├── application_tracker.py     # SQLite CRUD, status history, duplicate/UNKNOWN blocking, JSON migration
│   ├── cleanup_service.py         # Session workspace reset & close-time ephemeral data wipe
│   └── demo_service.py            # Isolated data/demo/ workspace and offline mock doc fallback
├── agents/
│   ├── resume_analyzer.py         # Fact-only extraction + ambiguity & grounding warnings
│   ├── job_research.py            # Multi-source coordination, failure isolation, 3-tier deduplication, India/fresher filters
│   ├── job_matcher.py             # 50/20/15/10/5 deterministic scoring + RapidFuzz aliases
│   ├── document_generator.py      # Tailored resume + cover letter generation & fact-grounding checks
│   └── application_submitter.py   # Pre-submission checks + Official API / Playwright / Manual Handoff
├── orchestrator/workflow.py       # Deterministic state machine & agent coordination
├── frontend-react/                # Primary Vite + React 19 + TypeScript + Tailwind v4 SPA
│   └── src/
│       ├── App.tsx                # 4-step workflow controller + beforeunload cleanup beacon
│       ├── api.ts                 # Typed fetch wrapper for /api/* endpoints
│       ├── types.ts               # Shared TypeScript interfaces matching Pydantic responses
│       └── components/            # StepperHeader, Step1Resume, Step2Jobs, Step3Documents, Step4Apply
└── frontend/                      # 7-page Streamlit UI + shared state helpers
```

---

## 2. REST API Layer (`api_server.py`)

`create_app()` builds a Starlette ASGI application with CORS enabled for Vite (`127.0.0.1:5173` / `localhost:5173`), automatic session workspace cleanup on server lifespan startup/shutdown (`clear_runtime_workspace`), and optional static mounting of `frontend-react/dist/`.

| Group | Endpoints | Responsibility |
| --- | --- | --- |
| Session & Health | `GET /api/health`, `GET /api/state`, `POST /api/session/cleanup`, `POST /api/session/reset` | Health check, full UI state snapshot, and ephemeral workspace wipe (triggered manually or via `navigator.sendBeacon`) |
| Step 1 — Resume | `POST /api/resume/upload`, `POST /api/profile/confirm` | Parse uploaded PDF/DOCX/TXT (Gemini with local fallback on 503/quota/timeout) and persist verified `CandidateProfile` |
| Step 2 — Discovery & Match | `POST /api/jobs/search`, `POST /api/jobs/manual`, `POST /api/matches/compute` | Aggregate Greenhouse, Lever, Arbeitnow, Remotive, Jobicy, Himalayas, Manual URL/paste, apply location & fresher bounds, compute 50/20/15/10/5 match scores |
| Step 3 — Documents & Approval | `GET /api/documents/{job_id}`, `POST /api/documents/generate`, `POST /api/documents/edit`, `POST /api/documents/approve`, `GET /api/documents/download` | Generate tailored `.docx` resumes/cover letters (with 503 local fallback), edit text (auto-invalidating prior approval), sign off `ApprovalRecord`, download contained `.docx` files |
| Step 4 — Submit & Track | `GET /api/applications`, `POST /api/applications/submit`, `POST /api/applications/{application_id}/status` | Create bound `SubmissionConfirmation`, execute channel (`OFFICIAL_API`, `PERMITTED_BROWSER`, `MANUAL_HANDOFF`), and update SQLite tracking statuses |
| Demo Workspace | `POST /api/demo/load`, `POST /api/demo/reset`, `POST /api/demo/exit` | Switch into isolated `data/demo/` without affecting live user data |

---

## 3. Multi-Source Discovery, Experience Bounds & AI Fallback

- **6 Public/Permitted Adapters (`services/job_sources.py`):** `GreenhouseJobSource`, `LeverJobSource`, `ArbeitnowJobSource`, `RemotiveJobSource`, `JobicyJobSource`, and `HimalayasJobSource`, alongside `ManualJobInputHandler` (SSRF-protected) and `[SAMPLE]` fixtures.
- **Strict Fresher / Entry-Level Filtering:** `extract_experience_years_bounds()` parses explicit role requirements (e.g. `0-2 years`, `2 to 12 years`, `8+ years`, `Intern`, `New Grad`, `Senior`) so selecting `Fresher / Entry-Level (0–2 yrs)` filters out mid/senior requirements reliably both server-side and in `Step2Jobs.tsx`.
- **Gemini 503 Resilience (`services/gemini_service.py` + `services/local_fallback.py`):** When the primary Gemini model returns `503 UNAVAILABLE` / transient overload, `GeminiService` retries with fallback models (`gemini-2.5-flash-lite`, `gemini-2.0-flash`, `gemini-2.0-flash-lite`), and `api_server.py` invokes `extract_profile_locally` or `generate_documents_locally` if all models remain overloaded or rate-limited.

---

## 4. Deterministic Workflow State Machine (`orchestrator/workflow.py`)

`WorkflowOrchestrator` validates every stage transition against `VALID_TRANSITIONS`:

```text
COLLECT_INPUT
   ├──▶ ANALYZE_RESUME ──▶ REVIEW_CANDIDATE (requires candidate.is_verified)
   └──▶ REVIEW_CANDIDATE
           └──▶ RESEARCH_JOBS (alias DISCOVER_JOBS)
                   └──▶ MATCH_JOBS
                           └──▶ AWAIT_JOB_SELECTION
                                   └──▶ GENERATE_DOCUMENTS / PENDING_HUMAN_APPROVAL (alias PENDING_APPROVAL)
                                           └──▶ APPROVED (requires ApprovalRecord + timestamp)
                                                   └──▶ READY_TO_SUBMIT (backend approval & validity checks)
                                                           └──▶ SUBMISSION_OR_MANUAL_HANDOFF
                                                                   ├──▶ TRACK_APPLICATION ──▶ COMPLETED (only on SUBMITTED)
                                                                   └──▶ TRACK_APPLICATION (paused on MANUAL_HANDOFF)
```

- Any stage can transition to `FAILED` (preserving `failed_stage`, `error_category`, `error_message`) or `CANCELLED` (from non-terminal stages).
- `retry_workflow` resumes from `failed_stage` and increments `retry_count`.
- `UNKNOWN` submission outcomes pause workflow progression and block automatic retry until reconciled.

---

## 5. Persistence & Cleanup Architecture

### Local JSON Storage (Intermediate & Draft State)
- `data/candidate_profiles/` — Confirmed candidate JSON (`confirmed_candidate_profile.json`, `<candidate_id>.json`).
- `data/discovered_jobs/jobs.json` — Normalized, deduplicated `JobPosting` list.
- `data/match_results/matches.json` — Separated `real_matches` and `sample_matches`.
- `data/generated_documents/` — `DocumentDraftRecord` metadata + draft text (`.docx` binaries reside in `storage/generated_documents/`).
- `data/approvals/` — `ApprovalRecord` JSON files.
- `data/workflows/` — Persisted `WorkflowState` JSON files.

### Ephemeral Session Cleanup (`services/cleanup_service.py`)
- `clear_runtime_workspace()` removes uploaded resumes (`storage/resumes/`), generated `.docx` binaries (`storage/generated_documents/`), runtime JSON stores under `data/`, and resets `data/browserpilot.db` when the user closes the session (`beforeunload` beacon), clicks **Clean Session**, or restarts the API server.

### SQLite Database (`services/database.py`, `data/browserpilot.db`)
Managed via `DatabaseManager` (`SCHEMA_VERSION = 1`, `PRAGMA foreign_keys = ON`, `PRAGMA journal_mode = WAL`):
- `schema_migrations` — Tracks applied schema version.
- `candidates` — Candidate summary metadata (excludes raw resume body and secrets).
- `workflows` — Persisted workflow state rows.
- `generated_documents` — Versioned document metadata (`UNIQUE(job_id, content_version)`).
- `approval_records` — Explicit human review decisions bound to workflow, candidate, job, document ID, and version.
- `applications` — Tracked applications (`UNIQUE(candidate_id, job_id)`).
- `submission_attempts` — Per-attempt audit log (`SUBMITTED`, `MANUAL_HANDOFF`, `FAILED`, `UNKNOWN`, provider confirmation).
- `application_status_history` — Immutable audit trail of status transitions.

---

## 6. Backend Safety Gates
1. **Candidate Verification Gate:** Orchestrator refuses discovery/matching and document generation unless `candidate.is_verified is True`.
2. **Approval Validation Gate (`services/approval_service.py`):** Blocks `READY_TO_SUBMIT` unless `ApprovalRecord.decision == APPROVED`, `decided_at` is set, documents are not stale, and `workflow_id`, `candidate_id`, `job_id`, `document_id`, and `content_version` all match.
3. **Final Confirmation Gate (`agents/application_submitter.py`):** Requires a separate `SubmissionConfirmation` bound to exact candidate/job fingerprints and document version immediately before any submission adapter executes.
4. **Duplicate / Uncertain Prevention (`services/application_tracker.py`):** Blocks re-submission when a prior attempt has status `SUBMITTED` or `UNKNOWN` until reconciled.
