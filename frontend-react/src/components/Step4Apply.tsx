import { useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Download,
  ExternalLink,
  Loader2,
  Send,
} from "lucide-react";
import { getDownloadUrl, submitApplication, updateApplicationStatus } from "../api";
import type {
  CandidateProfile,
  JobPosting,
  TrackedApplication,
  WorkflowState,
} from "../types";

interface Step4ApplyProps {
  profile: CandidateProfile | null;
  jobs: JobPosting[];
  selectedJobId: string | null;
  workflow: WorkflowState | null;
  applications: TrackedApplication[];
  onSubmitted: (apps: TrackedApplication[], wf: WorkflowState) => void;
  onApplicationsUpdated: (apps: TrackedApplication[]) => void;
  onBackToDocs: () => void;
  onBackToJobs: () => void;
}

const APP_STATUSES = [
  "MANUAL_SUBMISSION_REQUIRED",
  "SUBMITTED",
  "INTERVIEW",
  "OFFER",
  "REJECTED",
  "WITHDRAWN",
];

export function Step4Apply({
  profile,
  jobs,
  selectedJobId,
  workflow,
  applications,
  onSubmitted,
  onApplicationsUpdated,
  onBackToDocs,
  onBackToJobs,
}: Step4ApplyProps) {
  const targetJobId = workflow?.selected_job_id || selectedJobId || "";
  const selectedJob = jobs.find((j) => j.job_id === targetJobId) ?? null;

  const [channel, setChannel] = useState("manual_handoff");
  const [confirmed, setConfirmed] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [handoffUrl, setHandoffUrl] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const existingAppForJob = applications.find((a) => a.job_id === targetJobId) ?? null;
  const isReadyToSubmit =
    Boolean(workflow?.approval_granted) &&
    ["APPROVED", "READY_TO_SUBMIT"].includes(workflow?.current_stage ?? "");

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!targetJobId) return;
    setError(null);
    setStatusMessage(null);
    setSubmitting(true);
    try {
      const res = await submitApplication({
        job_id: targetJobId,
        channel,
        confirmed,
      });
      onSubmitted(res.applications, res.workflow);
      setHandoffUrl(res.submission.manual_handoff_url ?? selectedJob?.job_url ?? null);
      if (res.submission.status === "SUBMITTED") {
        setStatusMessage(
          `Application submitted! Confirmation: ${res.submission.provider_confirmation || "confirmed"}`
        );
      } else {
        setStatusMessage(
          "Application handoff prepared! Download your approved DOCX files and open the job page to finish applying."
        );
      }
      setConfirmed(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not submit application.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleStatusChange = async (appId: string, newStatus: string, note = "") => {
    setUpdatingId(appId);
    setError(null);
    try {
      const res = await updateApplicationStatus(appId, newStatus, note);
      onApplicationsUpdated(res.applications);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update status.");
    } finally {
      setUpdatingId(null);
    }
  };

  return (
    <div className="space-y-6">
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-lg font-bold text-slate-900">Step 4: Apply & Track</h2>
            <p className="mt-0.5 text-sm text-slate-600">
              Confirm your approved documents, open the official job page to apply, and track your status.
            </p>
          </div>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={onBackToDocs}
              className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              Back to Documents
            </button>
            <button
              type="button"
              onClick={onBackToJobs}
              className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              Apply to Another Job
            </button>
          </div>
        </div>

        {!profile || !selectedJob ? (
          <div className="mt-5 rounded-xl border border-dashed border-slate-300 bg-slate-50 p-6 text-center text-sm text-slate-600">
            Select a job and approve your tailored documents in <b>Step 3</b> to apply here.
          </div>
        ) : existingAppForJob && !isReadyToSubmit ? (
          <div className="mt-5 space-y-4 rounded-xl border border-emerald-200 bg-emerald-50/70 p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold text-emerald-950">
                  {selectedJob.title} — {selectedJob.company || "Company"}
                </div>
                <div className="mt-0.5 text-xs text-emerald-800">
                  Status: <b>{existingAppForJob.status}</b> • Version:{" "}
                  <code>{existingAppForJob.approved_document_version || "—"}</code>
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                <a
                  href={getDownloadUrl(selectedJob.job_id, "resume")}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-white px-3 py-1.5 text-xs font-semibold text-slate-800 ring-1 ring-slate-200 hover:bg-slate-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  Resume .docx
                </a>
                <a
                  href={getDownloadUrl(selectedJob.job_id, "cover_letter")}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-white px-3 py-1.5 text-xs font-semibold text-slate-800 ring-1 ring-slate-200 hover:bg-slate-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  Cover Letter .docx
                </a>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-3">
              {(handoffUrl || selectedJob.job_url) && (
                <a
                  href={(handoffUrl || selectedJob.job_url) ?? "#"}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2 text-sm font-semibold text-white shadow-xs hover:bg-indigo-700"
                >
                  Open Official Application Page
                  <ExternalLink className="h-4 w-4" />
                </a>
              )}
              {existingAppForJob.status === "MANUAL_SUBMISSION_REQUIRED" && (
                <button
                  type="button"
                  disabled={updatingId === existingAppForJob.application_id}
                  onClick={() =>
                    handleStatusChange(
                      existingAppForJob.application_id,
                      "SUBMITTED",
                      "Submitted manually on company portal"
                    )
                  }
                  className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-600 px-4 py-2 text-sm font-semibold text-white shadow-xs hover:bg-emerald-700 disabled:opacity-50"
                >
                  <CheckCircle2 className="h-4 w-4" />
                  Mark as Submitted
                </button>
              )}
            </div>
          </div>
        ) : !isReadyToSubmit ? (
          <div className="mt-5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900">
            <span>
              Documents for <b>{selectedJob.title}</b> are not approved yet. Approve them in Step 3 first.
            </span>
            <button
              type="button"
              onClick={onBackToDocs}
              className="rounded-xl bg-amber-600 px-4 py-2 text-xs font-semibold text-white hover:bg-amber-700"
            >
              Review & Approve in Step 3
            </button>
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="mt-5 space-y-4 rounded-xl border border-slate-200 bg-slate-50/70 p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="text-base font-bold text-slate-900">
                  {selectedJob.title} — {selectedJob.company || "Company"}
                </div>
                <div className="mt-0.5 text-xs text-slate-600">
                  Approved Version: <code>{workflow?.selected_document_version}</code> • URL:{" "}
                  {selectedJob.job_url || "Manual job (no URL)"}
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                <a
                  href={getDownloadUrl(selectedJob.job_id, "resume")}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-white px-3 py-1.5 text-xs font-semibold text-slate-800 ring-1 ring-slate-200 hover:bg-slate-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  Resume .docx
                </a>
                <a
                  href={getDownloadUrl(selectedJob.job_id, "cover_letter")}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-white px-3 py-1.5 text-xs font-semibold text-slate-800 ring-1 ring-slate-200 hover:bg-slate-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  Cover Letter .docx
                </a>
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Application Method
                </label>
                <select
                  value={channel}
                  onChange={(e) => setChannel(e.target.value)}
                  className="w-full rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-indigo-500"
                >
                  <option value="manual_handoff">Manual Handoff (Recommended — Safe & Reliable)</option>
                  <option value="official_api">Official Application API</option>
                  <option value="playwright">Permitted Playwright Flow</option>
                </select>
              </div>
            </div>

            <label className="flex cursor-pointer items-start gap-2.5 rounded-xl bg-white p-3.5 text-xs text-slate-800 ring-1 ring-slate-200">
              <input
                type="checkbox"
                checked={confirmed}
                onChange={(e) => setConfirmed(e.target.checked)}
                className="mt-0.5 rounded text-indigo-600"
              />
              <span>
                <b>Final Confirmation:</b> I confirm I want to prepare/submit my application for{" "}
                <b>{selectedJob.title}</b> using approved document version{" "}
                <code>{workflow?.selected_document_version}</code>.
              </span>
            </label>

            <div className="flex justify-end">
              <button
                type="submit"
                disabled={submitting}
                className="inline-flex items-center gap-2 rounded-xl bg-indigo-600 px-6 py-2.5 text-sm font-semibold text-white shadow-xs transition hover:bg-indigo-700 disabled:opacity-50"
              >
                {submitting ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
                {submitting ? "Processing..." : "Prepare / Submit Application"}
              </button>
            </div>
          </form>
        )}

        {error && (
          <div className="mt-4 flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}
        {statusMessage && (
          <div className="mt-4 flex items-start gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
            <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{statusMessage}</span>
          </div>
        )}
      </section>

      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
        <h3 className="text-base font-bold text-slate-900">
          Tracked Applications ({applications.length})
        </h3>
        {applications.length === 0 ? (
          <p className="mt-3 text-sm text-slate-500">No applications recorded in this session yet.</p>
        ) : (
          <div className="mt-4 space-y-3">
            {applications.map((app) => (
              <div
                key={app.application_id}
                className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-slate-200 p-4"
              >
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-bold text-slate-900">{app.job_title}</span>
                    <span className="text-xs text-slate-500">at {app.company || "Company"}</span>
                    <span className="rounded-full bg-indigo-50 px-2.5 py-0.5 text-[11px] font-semibold text-indigo-800">
                      {app.status}
                    </span>
                  </div>
                  <div className="mt-1 text-xs text-slate-500">
                    Method: {app.submission_method} • Doc Version: {app.approved_document_version || "—"}
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {app.job_url && (
                    <a
                      href={app.job_url}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-semibold text-indigo-600 hover:bg-slate-50"
                    >
                      Job Link
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  )}
                  <select
                    aria-label="Application Status"
                    disabled={updatingId === app.application_id}
                    value={app.status}
                    onChange={(e) => handleStatusChange(app.application_id, e.target.value)}
                    className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-800"
                  >
                    {APP_STATUSES.map((st) => (
                      <option key={st} value={st}>
                        {st}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
