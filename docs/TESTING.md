# Testing and Verification Strategy

JobPilot AI uses `pytest` across all implementation phases to verify schemas, resume parsing, mocked LLM extraction/generation, job discovery & deduplication, deterministic matching, orchestrator state transitions, version-bound approvals, SQLite submission tracking, UI integration, security hardening, and isolated offline demo flows.

## Running Tests

Activate or invoke the project virtual environment from the repository root:

```powershell
# Run the complete suite (Phases 1–12)
.\.venv\Scripts\python.exe -m pytest -v

# Run a single phase test module
.\.venv\Scripts\python.exe -m pytest tests/test_phase12_demo.py -v

# Verify dependency integrity
.\.venv\Scripts\python.exe -m pip check
```

> [!NOTE]
> On Windows, `tests/test_phase10_ui_integration.py` and UI tests in `tests/test_phase12_demo.py` use Streamlit `AppTest` (`asyncio` socketpair internally) and must be run in an environment that permits local loopback sockets.

## What Is Verified vs. Mocked / Unverified

| Component / Scope | Verification Method | Notes |
| --- | --- | --- |
| Config, redaction, containment (`Phase 1`, `Phase 11`) | Unit tests (`tmp_path` + `monkeypatch`) | Verified against synthetic secrets and traversal inputs |
| Schemas & Resume Parser (`Phase 2`) | Unit tests with generated PDF/DOCX/corrupted/encrypted fixtures | Verifies `SUCCESS`, `OCR_REQUIRED`, `PASSWORD_PROTECTED`, `FILE_TOO_LARGE`, `UNSUPPORTED_FORMAT` |
| Resume Analyzer (`Phase 3`) | Mocked Gemini client tests | Live `GEMINI_API_KEY` extraction is **not** run in automated tests |
| Job Research (`Phase 4`, `Phase 11`) | Mocked HTTP responses + real `SampleJobSource` + SSRF IP/DNS checks | Live Greenhouse/Arbeitnow network calls are mocked in CI |
| Job Matching (`Phase 5`) | Deterministic math & ranking unit tests | Pure local computation (`RapidFuzz` + alias map) |
| Orchestrator (`Phase 6`) | State machine & persistence unit tests | Enforces valid transitions, error mapping, retry/resume |
| Document Generation (`Phase 7`) | Mocked Gemini + real `python-docx` export + content-version hash tests | Verifies version bump, no fact invention, stale invalidation |
| Approval Gate (`Phase 8`) | Unit tests | Verifies approval binding & invalidation on edit/mismatch |
| SQLite & Submission Gate (`Phase 9`, `Phase 11`) | Real SQLite (`tmp_path`) + mocked HTTP/Playwright adapters | Live portal submissions and real CAPTCHA pages are **not** run |
| Streamlit UI Integration (`Phase 10`) | `streamlit.testing.v1.AppTest` across all 7 pages | Verifies navigation, persistence reload, error states, and state sync |
| Demo Workspace & Offline Journey (`Phase 12`) | `tests/test_phase12_demo.py` (unit + `AppTest`) | Verifies offline mock workflow & strict `data/demo/` reset isolation |

## Test Files Overview

- `tests/test_phase1_foundation.py` — Settings loading, directories, log secret redaction.
- `tests/test_phase2_schemas_and_parser.py` — Pydantic contracts and PDF/DOCX edge cases.
- `tests/test_phase3_resume_analyzer.py` — Structured extraction with mocked Gemini responses.
- `tests/test_phase4_job_research.py` — Greenhouse/Arbeitnow/manual/sample adapters and deduplication.
- `tests/test_phase5_job_matcher.py` — Weighted deterministic scoring, alias normalization, explanations.
- `tests/test_phase6_orchestrator.py` — Lifecycle transitions, invalid transition rejection, persistence.
- `tests/test_phase7_document_generation.py` — Tailored DOCX generation, grounded validation, stale detection.
- `tests/test_phase8_approval.py` — Explicit approval, rejection, needs-editing, and invalidation.
- `tests/test_phase9_submission.py` — SQLite schema/transactions, confirmation gates, Playwright/API handling.
- `tests/test_phase10_ui_integration.py` — Multi-page Streamlit `AppTest` navigation and persistence.
- `tests/test_phase11_hardening.py` — SSRF blocking, upload size/format guards, path containment, traceback redaction.
- `tests/test_phase12_demo.py` — Isolated `data/demo/` setup, offline mock documents, E2E UI walkthrough, sample-job external submission block, and safe reset.

## Latest Observed Verification Snapshot

- `.\.venv\Scripts\python.exe -m pytest -v`: **118 passed** across all 12 test modules (`tests/test_phase1_foundation.py` through `tests/test_phase12_demo.py`).
- `.\.venv\Scripts\python.exe -m pip check`: **No broken requirements found.**
- Streamlit headless startup + `GET /_stcore/health`: **200 ok** (with Gemini unconfigured).
