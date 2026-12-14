import type {
  AppStateSnapshot,
  CandidateProfile,
  DocumentBundleResponse,
  JobPosting,
  MatchBatchResult,
  SourceStatus,
  TrackedApplication,
  WorkflowState,
} from "./types";

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const message = (data && (data.error_message || data.error)) || `Request failed (${res.status})`;
    throw new Error(message);
  }
  return data as T;
}

export function getState(): Promise<AppStateSnapshot> {
  return requestJson<AppStateSnapshot>("/api/state");
}

export function cleanupSession(): Promise<AppStateSnapshot> {
  return requestJson<AppStateSnapshot>("/api/session/cleanup", { method: "POST" });
}

export async function uploadResume(
  file: File,
  targetRole: string,
  preferredLocation: string
): Promise<{ success: boolean; profile: CandidateProfile; warnings: string[] }> {
  const formData = new FormData();
  formData.append("file", file);
  formData.append("target_role", targetRole);
  formData.append("preferred_location", preferredLocation);
  return requestJson("/api/resume/upload", {
    method: "POST",
    body: formData,
  });
}

export function confirmProfile(updates: Record<string, unknown>): Promise<{
  success: boolean;
  profile: CandidateProfile;
  state: AppStateSnapshot;
}> {
  return requestJson("/api/profile/confirm", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(updates),
  });
}

export function searchJobs(payload: {
  keywords: string;
  location: string;
  experience_level: string;
  sources: string[];
  greenhouse_tokens: string[];
  lever_tokens: string[];
  include_sample: boolean;
}): Promise<{
  success: boolean;
  jobs: JobPosting[];
  matches: MatchBatchResult | null;
  source_statuses: SourceStatus[];
  warnings: string[];
}> {
  return requestJson("/api/jobs/search", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function addManualJob(payload: {
  title: string;
  company: string;
  location: string;
  job_url: string;
  description: string;
  fetch_from_url: boolean;
}): Promise<{
  success: boolean;
  added_job: JobPosting;
  jobs: JobPosting[];
  matches: MatchBatchResult | null;
}> {
  return requestJson("/api/jobs/manual", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function getDocumentsBundle(jobId: string): Promise<DocumentBundleResponse> {
  return requestJson(`/api/documents/${encodeURIComponent(jobId)}`);
}

export function generateDocuments(jobId: string, useDemoMock = false): Promise<DocumentBundleResponse> {
  return requestJson("/api/documents/generate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_id: jobId, use_demo_mock: useDemoMock }),
  });
}

export function editDocuments(payload: {
  job_id: string;
  resume_summary: string;
  cover_letter_text: string;
}): Promise<DocumentBundleResponse> {
  return requestJson("/api/documents/edit", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function approveDocuments(payload: {
  job_id: string;
  decision: "APPROVED" | "NEEDS_EDITING" | "REJECTED";
  reviewer_notes: string;
}): Promise<DocumentBundleResponse> {
  return requestJson("/api/documents/approve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function getDownloadUrl(jobId: string, docType: "resume" | "cover_letter"): string {
  return `/api/documents/download?job_id=${encodeURIComponent(jobId)}&doc_type=${encodeURIComponent(docType)}`;
}

export function submitApplication(payload: {
  job_id: string;
  channel: string;
  confirmed: boolean;
}): Promise<{
  success: boolean;
  submission: {
    status: string;
    manual_handoff_url?: string | null;
    provider_confirmation?: string | null;
    error_message?: string | null;
    application?: TrackedApplication | null;
  };
  workflow: WorkflowState;
  applications: TrackedApplication[];
}> {
  return requestJson("/api/applications/submit", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function updateApplicationStatus(
  applicationId: string,
  status: string,
  note: string
): Promise<{ success: boolean; applications: TrackedApplication[] }> {
  return requestJson(`/api/applications/${encodeURIComponent(applicationId)}/status`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status, note }),
  });
}

export function loadDemo(): Promise<{ success: boolean; state: AppStateSnapshot }> {
  return requestJson("/api/demo/load", { method: "POST" });
}

export function resetDemo(): Promise<{ success: boolean; state: AppStateSnapshot }> {
  return requestJson("/api/demo/reset", { method: "POST" });
}

export function exitDemo(): Promise<{ success: boolean; state: AppStateSnapshot }> {
  return requestJson("/api/demo/exit", { method: "POST" });
}
