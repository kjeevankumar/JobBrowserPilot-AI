import { useEffect, useState } from "react";
import { AlertTriangle, ArrowRight, CheckCircle2, FileText, Loader2, Upload } from "lucide-react";
import { confirmProfile, uploadResume } from "../api";
import type { AppStateSnapshot, CandidateProfile } from "../types";

interface Step1ResumeProps {
  profile: CandidateProfile | null;
  geminiConfigured: boolean;
  onProfileUpdated: (profile: CandidateProfile, state?: AppStateSnapshot) => void;
  onNext: () => void;
}

export function Step1Resume({ profile, geminiConfigured, onProfileUpdated, onNext }: Step1ResumeProps) {
  const [file, setFile] = useState<File | null>(null);
  const [uploadTargetRole, setUploadTargetRole] = useState("");
  const [uploadLocation, setUploadLocation] = useState("India");
  const [uploading, setUploading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Editable profile fields
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [location, setLocation] = useState("");
  const [targetRole, setTargetRole] = useState("");
  const [preferredLocation, setPreferredLocation] = useState("");
  const [expYears, setExpYears] = useState("");
  const [techSkills, setTechSkills] = useState("");
  const [softSkills, setSoftSkills] = useState("");

  useEffect(() => {
    if (!profile) return;
    setFullName(profile.full_name ?? "");
    setEmail(profile.email ?? "");
    setPhone(profile.phone ?? "");
    setLocation(profile.location ?? "");
    setTargetRole(profile.target_role ?? "");
    const pref = (profile.preferred_location ?? "").trim();
    setPreferredLocation(pref.toLowerCase() === "location" ? "" : pref);
    setExpYears(profile.experience_years != null ? String(profile.experience_years) : "");
    setTechSkills((profile.technical_skills.length ? profile.technical_skills : profile.skills).join(", "));
    setSoftSkills(profile.soft_skills.join(", "));
  }, [profile]);

  const handleUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!file) {
      setError("Choose a PDF or DOCX resume file first.");
      return;
    }
    setError(null);
    setNotice(null);
    setUploading(true);
    try {
      const res = await uploadResume(file, uploadTargetRole, uploadLocation);
      onProfileUpdated(res.profile);
      setNotice("Resume parsed! Review your details below and click Confirm & Find Jobs.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not parse resume.");
    } finally {
      setUploading(false);
    }
  };

  const handleConfirm = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!profile) return;
    setError(null);
    setNotice(null);
    setSaving(true);
    try {
      const parsedExp = expYears.trim() === "" ? null : Number(expYears.trim());
      if (parsedExp !== null && (Number.isNaN(parsedExp) || parsedExp < 0 || parsedExp > 70)) {
        throw new Error("Experience years must be a valid number (e.g. 0, 1.5, 3).");
      }
      const splitCsv = (raw: string) =>
        raw
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);

      const res = await confirmProfile({
        full_name: fullName.trim() || null,
        email: email.trim() || null,
        phone: phone.trim() || null,
        location: location.trim() || null,
        target_role: targetRole.trim() || null,
        preferred_location: preferredLocation.trim() || null,
        experience_years: parsedExp,
        technical_skills: splitCsv(techSkills),
        soft_skills: splitCsv(softSkills),
      });
      onProfileUpdated(res.profile, res.state);
      onNext();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save profile.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-6">
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h2 className="text-lg font-bold text-slate-900">Step 1: Upload Your Resume</h2>
            <p className="mt-1 text-sm text-slate-600">
              Upload a text-based PDF or DOCX resume. We extract only verified facts from your file.
            </p>
          </div>
          {!geminiConfigured && (
            <span className="rounded-lg bg-amber-50 px-3 py-1.5 text-xs font-medium text-amber-800 ring-1 ring-amber-200">
              Gemini API key not set — use <b>Try Demo</b> at the top for an instant walkthrough
            </span>
          )}
        </div>

        <form onSubmit={handleUpload} className="mt-5 space-y-4">
          <label className="flex cursor-pointer flex-col items-center justify-center rounded-xl border-2 border-dashed border-slate-300 bg-slate-50/70 px-6 py-7 text-center transition hover:border-indigo-400 hover:bg-indigo-50/40">
            <Upload className="h-8 w-8 text-indigo-600" />
            <span className="mt-2 text-sm font-semibold text-slate-800">
              {file ? file.name : "Click to choose your resume (.pdf or .docx)"}
            </span>
            <span className="mt-1 text-xs text-slate-500">
              {file ? `${(file.size / 1024).toFixed(0)} KB selected` : "Max 10 MB • Scanned images are not supported"}
            </span>
            <input
              type="file"
              accept=".pdf,.docx"
              className="hidden"
              onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            />
          </label>

          <div className="grid gap-4 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">
                Target Role (optional)
              </label>
              <input
                type="text"
                value={uploadTargetRole}
                onChange={(e) => setUploadTargetRole(e.target.value)}
                placeholder="e.g. Software Engineer, Python Developer, AI Intern"
                className="w-full rounded-xl border border-slate-300 px-3.5 py-2 text-sm text-slate-900 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">
                Preferred Location (optional)
              </label>
              <input
                type="text"
                value={uploadLocation}
                onChange={(e) => setUploadLocation(e.target.value)}
                placeholder="e.g. India, Bengaluru, Remote"
                className="w-full rounded-xl border border-slate-300 px-3.5 py-2 text-sm text-slate-900 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <button
              type="submit"
              disabled={uploading || !file}
              className="inline-flex items-center gap-2 rounded-xl bg-indigo-600 px-5 py-2.5 text-sm font-semibold text-white shadow-xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {uploading ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileText className="h-4 w-4" />}
              {uploading ? "Analyzing Resume..." : "Parse & Extract Profile"}
            </button>
          </div>
        </form>

        {error && (
          <div className="mt-4 flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}
        {notice && (
          <div className="mt-4 flex items-start gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
            <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{notice}</span>
          </div>
        )}
      </section>

      {profile && (
        <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="flex items-center gap-2">
                <h3 className="text-base font-bold text-slate-900">Review & Confirm Your Profile</h3>
                <span
                  className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${
                    profile.is_verified
                      ? "bg-emerald-100 text-emerald-800"
                      : "bg-amber-100 text-amber-800"
                  }`}
                >
                  {profile.is_verified ? "Verified" : "Needs Confirmation"}
                </span>
              </div>
              <p className="mt-0.5 text-xs text-slate-500">
                Source: {profile.source_resume_filename}
              </p>
            </div>
            {profile.is_verified && (
              <button
                type="button"
                onClick={onNext}
                className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800"
              >
                Skip to Find Jobs
                <ArrowRight className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          {profile.extraction_warnings.length > 0 && (
            <div className="mt-4 rounded-xl border border-amber-200 bg-amber-50/70 p-3.5 text-xs text-amber-900">
              <div className="font-semibold">Notes from resume check:</div>
              <ul className="mt-1 list-disc space-y-0.5 pl-4">
                {profile.extraction_warnings.map((w, idx) => (
                  <li key={idx}>{w}</li>
                ))}
              </ul>
            </div>
          )}

          <form onSubmit={handleConfirm} className="mt-5 space-y-4">
            <div className="grid gap-4 sm:grid-cols-3">
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Full Name</label>
                <input
                  type="text"
                  value={fullName}
                  onChange={(e) => setFullName(e.target.value)}
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Email</label>
                <input
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Phone</label>
                <input
                  type="text"
                  value={phone}
                  onChange={(e) => setPhone(e.target.value)}
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-4">
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Target Role</label>
                <input
                  type="text"
                  value={targetRole}
                  onChange={(e) => setTargetRole(e.target.value)}
                  placeholder="e.g. Software Engineer"
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Preferred Location</label>
                <input
                  type="text"
                  value={preferredLocation}
                  onChange={(e) => setPreferredLocation(e.target.value)}
                  placeholder="India, Bengaluru, Remote"
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Current City</label>
                <input
                  type="text"
                  value={location}
                  onChange={(e) => setLocation(e.target.value)}
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Experience (Years)
                </label>
                <input
                  type="text"
                  value={expYears}
                  onChange={(e) => setExpYears(e.target.value)}
                  placeholder="0 for fresher"
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Technical Skills (comma-separated)
                </label>
                <textarea
                  rows={2}
                  value={techSkills}
                  onChange={(e) => setTechSkills(e.target.value)}
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Soft Skills (comma-separated)
                </label>
                <textarea
                  rows={2}
                  value={softSkills}
                  onChange={(e) => setSoftSkills(e.target.value)}
                  className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm outline-none focus:border-indigo-500"
                />
              </div>
            </div>

            {(profile.experience.length > 0 || profile.education.length > 0 || profile.projects.length > 0) && (
              <div className="grid gap-4 rounded-xl bg-slate-50 p-4 sm:grid-cols-3">
                <div>
                  <div className="text-xs font-bold uppercase tracking-wider text-slate-500">
                    Experience ({profile.experience.length})
                  </div>
                  <div className="mt-2 space-y-2 text-xs text-slate-700">
                    {profile.experience.length === 0 && <span className="text-slate-400">Fresher / No entries</span>}
                    {profile.experience.map((exp, idx) => (
                      <div key={idx} className="rounded-lg bg-white p-2.5 ring-1 ring-slate-200/80">
                        <div className="font-semibold text-slate-900">{exp.title}</div>
                        <div className="text-slate-500">{exp.company}</div>
                      </div>
                    ))}
                  </div>
                </div>

                <div>
                  <div className="text-xs font-bold uppercase tracking-wider text-slate-500">
                    Education ({profile.education.length})
                  </div>
                  <div className="mt-2 space-y-2 text-xs text-slate-700">
                    {profile.education.length === 0 && <span className="text-slate-400">None listed</span>}
                    {profile.education.map((edu, idx) => (
                      <div key={idx} className="rounded-lg bg-white p-2.5 ring-1 ring-slate-200/80">
                        <div className="font-semibold text-slate-900">
                          {[edu.degree, edu.field_of_study].filter(Boolean).join(" • ") || "Degree"}
                        </div>
                        <div className="text-slate-500">{edu.institution}</div>
                      </div>
                    ))}
                  </div>
                </div>

                <div>
                  <div className="text-xs font-bold uppercase tracking-wider text-slate-500">
                    Projects ({profile.projects.length})
                  </div>
                  <div className="mt-2 space-y-2 text-xs text-slate-700">
                    {profile.projects.length === 0 && <span className="text-slate-400">None listed</span>}
                    {profile.projects.map((proj, idx) => (
                      <div key={idx} className="rounded-lg bg-white p-2.5 ring-1 ring-slate-200/80">
                        <div className="font-semibold text-slate-900">{proj.name}</div>
                        {proj.technologies.length > 0 && (
                          <div className="mt-0.5 text-slate-500">{proj.technologies.join(", ")}</div>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            )}

            <div className="flex justify-end pt-2">
              <button
                type="submit"
                disabled={saving}
                className="inline-flex items-center gap-2 rounded-xl bg-emerald-600 px-6 py-2.5 text-sm font-semibold text-white shadow-xs transition hover:bg-emerald-700 disabled:opacity-50"
              >
                {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : <CheckCircle2 className="h-4 w-4" />}
                Confirm Profile & Find Jobs
                <ArrowRight className="h-4 w-4" />
              </button>
            </div>
          </form>
        </section>
      )}
    </div>
  );
}
