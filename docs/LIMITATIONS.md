# Known Limitations and Scope Boundaries

JobPilot AI MVP v2.0 is intentionally scoped as a local, human-supervised job search assistant. The following limitations and unverified external dependencies apply:

## 1. Live External Services Not Exercised Without Credentials / Explicit Consent

- **Gemini API Live Verification**: Default repository setups without a `.env` file (`GEMINI_API_KEY` and `GEMINI_MODEL`) cannot execute live Gemini resume extraction or live Gemini tailoring. All automated tests mock Gemini responses; Demo Mode uses an explicit `[DEMO MOCK FALLBACK]` offline generator. Live Gemini prompt quality and model quota behavior depend on the user's own API key and chosen model.
- **Real Job Portal Submissions**: End-to-end automated submission against live third-party employer ATS sites (Greenhouse, Lever, Workday, LinkedIn, Indeed, etc.) has **not** been executed in this repository. Without an explicit permitted domain list and portal-specific flow or authenticated official API resolver, `ApplicationSubmissionAgent` intentionally routes real URLs to `MANUAL_HANDOFF`.

## 2. Job Source Limitations

- **Greenhouse Board Tokens**: Greenhouse only returns postings for companies whose public board tokens are explicitly supplied by the user (`GREENHOUSE_BOARD_TOKENS` or UI input). Unknown, private, or typoed board tokens return source warnings rather than universal job search results.
- **Arbeitnow Public Feed**: Arbeitnow is a public general board primarily weighted toward European and remote tech roles. Attribution (`Source: Arbeitnow (https://www.arbeitnow.com)`) must be preserved, and network outages/rate limits degrade gracefully with warnings.
- **Manual URL Fetching**: Server-rendered HTML/JSON-LD job pages parse reliably, whereas heavily JavaScript-rendered SPAs, login-walled listings, or anti-bot pages require pasting the job description text manually.

## 3. Resume Parsing Limitations

- **No OCR Support**: `services/resume_parser.py` extracts embedded text from PDF (PyMuPDF) and DOCX (`python-docx`). Image-only scanned PDFs return `OCR_REQUIRED` rather than invoking OCR.
- **Legacy `.doc` Not Supported**: Old binary Microsoft Word `.doc` files (OLE2 format) and password-protected PDFs are rejected cleanly with clear error statuses.
- **Max File Size**: Uploaded resumes are capped at **10 MB** (`MAX_RESUME_BYTES`).

## 4. Document Generation & Approval Constraints

- **DOCX Output Only**: Tailored resumes and cover letters are generated as clean ATS-friendly `.docx` files (not compiled to PDF).
- **Strict Grounding & Stale Invalidation**: Editing candidate profile facts, changing the selected job, or altering document files invalidates existing approvals (`INVALIDATED`) and requires regeneration/re-approval before submission.

## 5. Single-User Local MVP Scope

- JobPilot AI stores files and SQLite state locally on disk and manages one active workflow/session at a time per workspace (`data/` or `data/demo/`).
- It is **not** multi-tenant, **not** hardened for public internet exposure, and does not provide multi-user login or server-side encrypted storage at rest.

## 6. Windows Sandbox Note (Developer Environment)

- In restricted Windows sandboxes that block local loopback `socketpair()` calls, `streamlit.testing.v1.AppTest`, Playwright browser launch, and live Streamlit server startup require running in a normal unsandboxed local PowerShell session (all non-loopback unit tests run cleanly in restricted mode).
