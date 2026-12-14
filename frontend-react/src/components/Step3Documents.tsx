import { useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Download,
  Edit3,
  FileText,
  Loader2,
  Sparkles,
} from "lucide-react";
import {
  approveDocuments,
  editDocuments,
  generateDocuments,
  getDocumentsBundle,
  getDownloadUrl,
} from "../api";
import type { CandidateProfile, DocumentBundleResponse, JobPosting, WorkflowState } from "../types";

interface Step3DocumentsProps {
  profile: CandidateProfile | null;
  jobs: JobPosting[];
  selectedJobId: string | null;
  demoMode: boolean;
  geminiConfigured: boolean;
  onJobChange: (jobId: string) => void;
  onWorkflowUpdated: (wf: WorkflowState | null) => void;
  onBackToJobs: () => void;
  onProceedToApply: () => void;
}

export function Step3Documents({
  profile,
  jobs,
  selectedJobId,
  demoMode,
  geminiConfigured,
  onJobChange,
  onWorkflowUpdated,
  onBackToJobs,
  onProceedToApply,
}: Step3DocumentsProps) {
  const activeJobId = selectedJobId || jobs[0]?.job_id || "";

  const [bundle, setBundle] = useState<DocumentBundleResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [savingEdit, setSavingEdit] = useState(false);
  const [approving, setApproving] = useState(false);
  const [activeTab, setActiveTab] = useState<"resume" | "cover" | "edit">("resume");
  const [resumeSummaryEdit, setResumeSummaryEdit] = useState("");
  const [coverLetterEdit, setCoverLetterEdit] = useState("");
  const [reviewerNotes, setReviewerNotes] = useState("");
  const [fallbackNotice, setFallbackNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadBundle = async (jobId: string) => {
    if (!jobId || !profile) return;
    setLoading(true);
    setError(null);
    try {
      const data = await getDocumentsBundle(jobId);
      setBundle(data);
      if (data.record) {
        setResumeSummaryEdit(data.record.resume_draft.summary);
        setCoverLetterEdit(data.record.cover_letter_draft.full_text);
      }
      if (data.workflow) onWorkflowUpdated(data.workflow);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load job documents.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (activeJobId && profile) {
      loadBundle(activeJobId);
    }
  }, [activeJobId, profile?.candidate_id]);

  const handleGenerate = async (useDemoMock = false) => {
    if (!activeJobId) return;
    setGenerating(true);
    setError(null);
    setFallbackNotice(null);
    try {
      const res = await generateDocuments(activeJobId, useDemoMock);
      setBundle(res);
      if (res.fallback_used) {
        setFallbackNotice(
          "Gemini AI is currently busy (503). Prepared a clean fact-grounded draft locally using your verified resume facts — review, edit, or download below."
        );
      }
      if (res.record) {
        setResumeSummaryEdit(res.record.resume_draft.summary);
        setCoverLetterEdit(res.record.cover_letter_draft.full_text);
      }
      onWorkflowUpdated(res.workflow);
      setActiveTab("resume");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Document generation failed.");
    } finally {
      setGenerating(false);
    }
  };

  const handleSaveEdit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeJobId) return;
    setSavingEdit(true);
    setError(null);
    try {
      const res = await editDocuments({
        job_id: activeJobId,
        resume_summary: resumeSummaryEdit,
        cover_letter_text: coverLetterEdit,
      });
      setBundle(res);
      onWorkflowUpdated(res.workflow);
      setActiveTab("resume");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save document edits.");
    } finally {
      setSavingEdit(false);
    }
  };

  const handleApprove = async (decision: "APPROVED" | "NEEDS_EDITING" | "REJECTED") => {
    if (!activeJobId) return;
    setApproving(true);
    setError(null);
    try {
      const res = await approveDocuments({
        job_id: activeJobId,
        decision,
        reviewer_notes: reviewerNotes,
      });
      setBundle(res);
      onWorkflowUpdated(res.workflow);
      if (decision === "APPROVED" && res.validation.is_valid) {
        onProceedToApply();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Approval failed.");
    } finally {
      setApproving(false);
    }
  };

  if (!profile || !profile.is_verified) {
    return (
      <div className="rounded-2xl border border-amber-200 bg-amber-50 p-6 text-sm text-amber-900">
        Please upload and confirm your resume in <b>Step 1</b> before preparing tailored documents.
      </div>
    );
  }

  if (jobs.length === 0) {
    return (
      <div className="rounded-2xl border border-slate-200 bg-white p-8 text-center">
        <p className="text-sm text-slate-600">No jobs selected yet. Find a job in Step 2 first.</p>
        <button
          type="button"
          onClick={onBackToJobs}
          className="mt-4 inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2 text-sm font-semibold text-white"
        >
          <ArrowLeft className="h-4 w-4" />
          Back to Find Jobs
        </button>
      </div>
    );
  }

  const record = bundle?.record ?? null;
  const currentJob = bundle?.job ?? jobs.find((j) => j.job_id === activeJobId) ?? jobs[0];

  return (
    <div className="space-y-6">
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="min-w-0 flex-1">
            <h2 className="text-lg font-bold text-slate-900">Step 3: Tailor & Approve Documents</h2>
            <p className="mt-0.5 text-sm text-slate-600">
              Generate a fact-checked tailored resume and cover letter for your chosen job, then approve it to unlock Apply.
            </p>
          </div>
          <button
            type="button"
            onClick={onBackToJobs}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Change Job
          </button>
        </div>

        <div className="mt-4 grid gap-3 rounded-xl bg-slate-50 p-4 sm:grid-cols-12">
          <div className="sm:col-span-7">
            <label className="mb-1 block text-xs font-semibold text-slate-600">Selected Job</label>
            <select
              value={activeJobId}
              onChange={(e) => onJobChange(e.target.value)}
              className="w-full rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-900 outline-none focus:border-indigo-500"
            >
              {jobs.map((j) => (
                <option key={j.job_id} value={j.job_id}>
                  {j.is_sample ? "[SAMPLE] " : ""}
                  {j.title} — {j.company || "Company"} ({j.location || "Unspecified"})
                </option>
              ))}
            </select>
          </div>

          <div className="flex items-end justify-end gap-2 sm:col-span-5">
            {demoMode && !geminiConfigured ? (
              <button
                type="button"
                disabled={generating}
                onClick={() => handleGenerate(true)}
                className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-2 text-sm font-semibold text-white shadow-xs hover:bg-indigo-700 disabled:opacity-50"
              >
                {generating ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
                {generating ? "Drafting..." : "Generate Demo Docs (Offline)"}
              </button>
            ) : (
              <button
                type="button"
                disabled={generating}
                onClick={() => handleGenerate(false)}
                className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-2 text-sm font-semibold text-white shadow-xs hover:bg-indigo-700 disabled:opacity-50"
              >
                {generating ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileText className="h-4 w-4" />}
                {generating ? "Tailoring with AI..." : record ? "Regenerate Tailored Docs" : "Generate Tailored Docs"}
              </button>
            )}
          </div>
        </div>

        {error && (
          <div className="mt-4 flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}
        {fallbackNotice && (
          <div className="mt-4 flex items-start gap-2 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
            <Sparkles className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{fallbackNotice}</span>
          </div>
        )}
      </section>

      {loading ? (
        <div className="flex items-center justify-center rounded-2xl border border-slate-200 bg-white p-12 text-sm text-slate-500">
          <Loader2 className="mr-2 h-4 w-4 animate-spin" />
          Loading document drafts...
        </div>
      ) : !record ? (
        <div className="rounded-2xl border border-dashed border-slate-300 bg-white p-10 text-center text-sm text-slate-500">
          Click <b>Generate Tailored Docs</b> above to prepare a customized resume and cover letter for{" "}
          <b>{currentJob.title}</b>.
        </div>
      ) : (
        <div className="space-y-6">
          {(record.documents.fact_check_warnings.length > 0 || record.documents.is_stale) && (
            <div className="rounded-2xl border border-amber-200 bg-amber-50 p-4 text-xs text-amber-900">
              {record.documents.is_stale && (
                <div className="font-bold">
                  Stale Draft: {record.documents.stale_reason} — please regenerate before approving.
                </div>
              )}
              {record.documents.fact_check_warnings.length > 0 && (
                <ul className="mt-1 list-disc space-y-0.5 pl-4">
                  {record.documents.fact_check_warnings.map((w, idx) => (
                    <li key={idx}>{w}</li>
                  ))}
                </ul>
              )}
            </div>
          )}

          <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-4">
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => setActiveTab("resume")}
                  className={`rounded-xl px-3.5 py-2 text-xs font-semibold transition ${
                    activeTab === "resume"
                      ? "bg-slate-900 text-white"
                      : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                  }`}
                >
                  Tailored Resume
                </button>
                <button
                  type="button"
                  onClick={() => setActiveTab("cover")}
                  className={`rounded-xl px-3.5 py-2 text-xs font-semibold transition ${
                    activeTab === "cover"
                      ? "bg-slate-900 text-white"
                      : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                  }`}
                >
                  Cover Letter
                </button>
                <button
                  type="button"
                  onClick={() => setActiveTab("edit")}
                  className={`inline-flex items-center gap-1 rounded-xl px-3.5 py-2 text-xs font-semibold transition ${
                    activeTab === "edit"
                      ? "bg-slate-900 text-white"
                      : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                  }`}
                >
                  <Edit3 className="h-3.5 w-3.5" />
                  Edit Text
                </button>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <span className="rounded-full bg-slate-100 px-2.5 py-1 text-[11px] font-semibold text-slate-700">
                  Version: {record.documents.content_version}
                </span>
                <a
                  href={getDownloadUrl(activeJobId, "resume")}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  Resume .docx
                </a>
                <a
                  href={getDownloadUrl(activeJobId, "cover_letter")}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  Cover Letter .docx
                </a>
              </div>
            </div>

            {activeTab === "resume" && (
              <div className="mt-5 space-y-5 rounded-xl border border-slate-200/80 bg-slate-50/50 p-6">
                <div>
                  <h3 className="text-xl font-bold text-slate-900">{profile.full_name || "Candidate"}</h3>
                  <p className="mt-0.5 text-xs text-slate-500">
                    {[profile.email, profile.phone, profile.location].filter(Boolean).join(" • ")}
                  </p>
                </div>

                <div>
                  <h4 className="text-xs font-bold uppercase tracking-wider text-slate-500">
                    Professional Summary
                  </h4>
                  <p className="mt-1.5 text-sm leading-relaxed text-slate-800">
                    {record.resume_draft.summary || "—"}
                  </p>
                </div>

                <div>
                  <h4 className="text-xs font-bold uppercase tracking-wider text-slate-500">
                    Prioritized Skills
                  </h4>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {record.resume_draft.prioritized_skills.map((skill) => (
                      <span
                        key={skill}
                        className="rounded-full bg-indigo-50 px-2.5 py-0.5 text-xs font-medium text-indigo-800 ring-1 ring-indigo-200/70"
                      >
                        {skill}
                      </span>
                    ))}
                  </div>
                </div>

                {record.resume_draft.experience_sections.length > 0 && (
                  <div>
                    <h4 className="text-xs font-bold uppercase tracking-wider text-slate-500">
                      Experience
                    </h4>
                    <div className="mt-2 space-y-3">
                      {record.resume_draft.experience_sections.map((exp, idx) => (
                        <div key={idx} className="rounded-lg bg-white p-3.5 ring-1 ring-slate-200/70">
                          <div className="flex flex-wrap justify-between text-sm font-semibold text-slate-900">
                            <span>
                              {exp.title} — {exp.company}
                            </span>
                            <span className="text-xs font-normal text-slate-500">
                              {[exp.start_date, exp.is_current ? "Present" : exp.end_date]
                                .filter(Boolean)
                                .join(" – ")}
                            </span>
                          </div>
                          <ul className="mt-1.5 list-disc space-y-1 pl-4 text-xs text-slate-700">
                            {exp.bullets.map((b, bIdx) => (
                              <li key={bIdx}>{b}</li>
                            ))}
                          </ul>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {record.resume_draft.project_sections.length > 0 && (
                  <div>
                    <h4 className="text-xs font-bold uppercase tracking-wider text-slate-500">
                      Projects
                    </h4>
                    <div className="mt-2 space-y-2">
                      {record.resume_draft.project_sections.map((proj, idx) => (
                        <div key={idx} className="rounded-lg bg-white p-3 ring-1 ring-slate-200/70">
                          <div className="text-sm font-semibold text-slate-900">{proj.name}</div>
                          {proj.description && (
                            <p className="mt-0.5 text-xs text-slate-700">{proj.description}</p>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}

            {activeTab === "cover" && (
              <div className="mt-5 space-y-3 rounded-xl border border-slate-200/80 bg-slate-50/50 p-6">
                {record.cover_letter_draft.subject && (
                  <div className="text-sm font-bold text-slate-900">
                    Subject: {record.cover_letter_draft.subject}
                  </div>
                )}
                <div className="whitespace-pre-wrap text-sm leading-relaxed text-slate-800">
                  {record.cover_letter_draft.full_text}
                </div>
              </div>
            )}

            {activeTab === "edit" && (
              <form onSubmit={handleSaveEdit} className="mt-5 space-y-4">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Tailored Resume Summary
                  </label>
                  <textarea
                    rows={3}
                    value={resumeSummaryEdit}
                    onChange={(e) => setResumeSummaryEdit(e.target.value)}
                    className="w-full rounded-xl border border-slate-300 px-3.5 py-2.5 text-sm outline-none focus:border-indigo-500"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Cover Letter Text
                  </label>
                  <textarea
                    rows={9}
                    value={coverLetterEdit}
                    onChange={(e) => setCoverLetterEdit(e.target.value)}
                    className="w-full rounded-xl border border-slate-300 px-3.5 py-2.5 text-sm outline-none focus:border-indigo-500"
                  />
                </div>
                <div className="flex justify-end">
                  <button
                    type="submit"
                    disabled={savingEdit}
                    className="inline-flex items-center gap-2 rounded-xl bg-slate-900 px-5 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
                  >
                    {savingEdit && <Loader2 className="h-4 w-4 animate-spin" />}
                    Save New Version
                  </button>
                </div>
              </form>
            )}
          </section>

          <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
            <div className="flex flex-wrap items-center justify-between gap-4">
              <div>
                <h3 className="text-base font-bold text-slate-900">Approve This Version to Apply</h3>
                <p className="mt-0.5 text-xs text-slate-600">
                  Nothing is sent automatically. Approving confirms you reviewed version{" "}
                  <code>{record.documents.content_version}</code>.
                </p>
              </div>
              {bundle?.validation.is_valid && (
                <span className="inline-flex items-center gap-1 rounded-full bg-emerald-100 px-3 py-1 text-xs font-semibold text-emerald-800">
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  Approved & Ready to Apply
                </span>
              )}
            </div>

            <div className="mt-4 flex flex-wrap items-center gap-3">
              <input
                type="text"
                value={reviewerNotes}
                onChange={(e) => setReviewerNotes(e.target.value)}
                placeholder="Optional note (e.g. Verified skills & wording)"
                className="min-w-[240px] flex-1 rounded-xl border border-slate-300 px-3.5 py-2 text-sm outline-none focus:border-indigo-500"
              />
              <button
                type="button"
                disabled={approving || record.documents.is_stale}
                onClick={() => handleApprove("APPROVED")}
                className="inline-flex items-center gap-2 rounded-xl bg-emerald-600 px-5 py-2.5 text-sm font-semibold text-white shadow-xs transition hover:bg-emerald-700 disabled:opacity-50"
              >
                {approving ? <Loader2 className="h-4 w-4 animate-spin" /> : <CheckCircle2 className="h-4 w-4" />}
                Approve & Continue to Apply
                <ArrowRight className="h-4 w-4" />
              </button>
              {bundle?.validation.is_valid && (
                <button
                  type="button"
                  onClick={onProceedToApply}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2.5 text-sm font-semibold text-white hover:bg-slate-800"
                >
                  Go to Apply
                  <ArrowRight className="h-4 w-4" />
                </button>
              )}
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
