import { useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  Building2,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  Loader2,
  MapPin,
  Plus,
  Search,
  SlidersHorizontal,
} from "lucide-react";
import { addManualJob, searchJobs } from "../api";
import type {
  CandidateProfile,
  JobPosting,
  MatchBatchResult,
  RankedJobMatch,
  SourceStatus,
} from "../types";

interface Step2JobsProps {
  profile: CandidateProfile | null;
  jobs: JobPosting[];
  matches: MatchBatchResult | null;
  presetGreenhouseTokens: string[];
  presetLeverTokens: string[];
  sourceStatuses: SourceStatus[];
  searchWarnings: string[];
  onResults: (
    jobs: JobPosting[],
    matches: MatchBatchResult | null,
    statuses: SourceStatus[],
    warnings: string[]
  ) => void;
  onSelectJobForDocs: (jobId: string) => void;
}

const EXPERIENCE_OPTIONS = [
  "Fresher / Entry-Level (0-2 yrs)",
  "Internship",
  "Entry / Junior",
  "Mid-Level",
  "Senior",
  "Any",
];

const SOURCE_ITEMS = [
  { id: "lever", label: "Lever (Paytm, Meesho, Zeta, CRED)" },
  { id: "greenhouse", label: "Greenhouse (InMobi, Zscaler, MongoDB, Databricks, Stripe, Rubrik)" },
  { id: "remotive", label: "Remotive (Remote Worldwide / India)" },
  { id: "jobicy", label: "Jobicy (India / APAC Remote)" },
  { id: "himalayas", label: "Himalayas (Entry & Remote)" },
  { id: "arbeitnow", label: "Arbeitnow (EU & Remote)" },
  { id: "sample", label: "Sample Demo Jobs" },
];

const SENIOR_TITLE_RE =
  /\b(?:senior|sr\.?|lead|staff|principal|architect|manager|director|vp|avp|dgm|gm|head\s+of|chief|distinguished|am\/m|(?:sde|swe|engineer|developer|scientist|analyst)[\s-]*(?:2|3|4|5|ii|iii|iv)|sde[\s-]?2|sde[\s-]?3|sde[\s-]?ii|sde[\s-]?iii|swe[\s-]?ii|swe[\s-]?iii|level\s*[2345]|l[3456]|ii|iii|iv)\b/i;

const RANGE_YEARS_RE =
  /(?<![\$,₹\d.\-–—])(\d{1,2})\s*(?:\+|years?|yrs?)?\s*(?:-|–|—|\bto\b)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b/gi;

const SINGLE_YEARS_RE =
  /(?:(?<![\$,₹\d.\-–—])(\d{1,2})\s*(?:\+|\s+plus)\s*(?:years?|yrs?)\b|\b(?:minimum(?:\s+of)?|min\.?|at\s+least|requires?|requiring)\s+(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b|(?<![\$,₹\d.\-–—])(\d{1,2})\s*\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:[a-z/&,-]+\s+){0,4}(?:experience|exp\.?|working|building|developing|designing|industry|software|engineering|professional|relevant|hands-on|hands\s+on)\b)/gi;

const NON_EXP_CONTEXT_RE =
  /(?:per\s+year|\/\s*year|per\s+annum|annually|\byears?\s+(?:old|ago|in\s+business|of\s+innovation|history|warranty)\b)/i;

function matchesExperienceClient(job: JobPosting, expLevel: string): boolean {
  const exp = expLevel.trim().toLowerCase();
  if (!exp || exp === "any") return true;

  const title = job.title || "";
  const fullText = `${title}\n${job.experience_requirement || ""}\n${job.description}`;

  if (
    exp === "fresher / entry-level (0-2 yrs)" ||
    exp === "entry / junior" ||
    exp === "internship"
  ) {
    if (SENIOR_TITLE_RE.test(title)) return false;

    for (const m of fullText.matchAll(RANGE_YEARS_RE)) {
      const idx = m.index ?? 0;
      const snippet = fullText.slice(Math.max(0, idx - 12), idx + m[0].length + 30);
      if (NON_EXP_CONTEXT_RE.test(snippet)) continue;
      const lo = Number(m[1]);
      const hi = Number(m[2]);
      if (lo <= hi && hi <= 30 && (lo >= 2 || hi > 2.5)) return false;
    }

    for (const m of fullText.matchAll(SINGLE_YEARS_RE)) {
      const idx = m.index ?? 0;
      const snippet = fullText.slice(Math.max(0, idx - 12), idx + m[0].length + 30);
      if (NON_EXP_CONTEXT_RE.test(snippet)) continue;
      const val = Number(m[1] || m[2] || m[3]);
      if (val >= 2 && val <= 30) return false;
    }

    if (exp === "internship") {
      return /\b(?:intern|internship|co-op|trainee|apprentice)\b/i.test(fullText);
    }
    if (exp === "entry / junior") {
      return /\b(?:fresher|freshers|entry[\s-]?level|new\s+grad|graduate|trainee|intern|internship|junior|jr\.?|associate|sde[\s-]?1|sde[\s-]?i|0\s*(?:-|–|\bto\b)\s*[12]\s*\+?\s*(?:years?|yrs?))\b/i.test(
        fullText
      );
    }
  }
  return true;
}

export function Step2Jobs({
  profile,
  jobs,
  matches,
  presetGreenhouseTokens,
  presetLeverTokens,
  sourceStatuses,
  searchWarnings,
  onResults,
  onSelectJobForDocs,
}: Step2JobsProps) {
  const defaultKeywords =
    profile?.target_role ||
    (profile?.technical_skills?.slice(0, 3).join(", ") ?? "") ||
    "software engineer, python, developer";
  const rawLoc = (profile?.preferred_location ?? "").trim();
  const defaultLoc = rawLoc && rawLoc.toLowerCase() !== "location" ? rawLoc : "India";
  const isFresherProfile =
    profile == null ||
    (profile.experience_years != null && profile.experience_years < 2) ||
    (profile.experience_years == null && profile.experience.length === 0);

  const [keywords, setKeywords] = useState(defaultKeywords);
  const [location, setLocation] = useState(defaultLoc);
  const [experienceLevel, setExperienceLevel] = useState(
    isFresherProfile ? "Fresher / Entry-Level (0-2 yrs)" : "Any"
  );
  const [selectedSources, setSelectedSources] = useState<string[]>([
    "lever",
    "greenhouse",
    "remotive",
    "jobicy",
    "himalayas",
    "arbeitnow",
  ]);
  const [ghTokens, setGhTokens] = useState(presetGreenhouseTokens.join(", "));
  const [leverTokens, setLeverTokens] = useState(presetLeverTokens.join(", "));
  const [minScore, setMinScore] = useState(0);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [showManual, setShowManual] = useState(false);
  const [expandedJobId, setExpandedJobId] = useState<string | null>(null);

  // Manual job form
  const [manualTitle, setManualTitle] = useState("");
  const [manualCompany, setManualCompany] = useState("");
  const [manualLocation, setManualLocation] = useState("India");
  const [manualUrl, setManualUrl] = useState("");
  const [manualDesc, setManualDesc] = useState("");

  const [searching, setSearching] = useState(false);
  const [addingManual, setAddingManual] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (profile?.target_role) {
      setKeywords(profile.target_role);
    }
    const pLoc = (profile?.preferred_location ?? "").trim();
    if (pLoc && pLoc.toLowerCase() !== "location") {
      setLocation(pLoc);
    }
  }, [profile?.candidate_id]);

  const toggleSource = (id: string) => {
    setSelectedSources((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]
    );
  };

  const handleSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (selectedSources.length === 0) {
      setError("Pick at least one job source under Options.");
      return;
    }
    setError(null);
    setSearching(true);
    try {
      const splitTokens = (raw: string) =>
        raw
          .split(",")
          .map((t) => t.trim())
          .filter(Boolean);
      const res = await searchJobs({
        keywords,
        location,
        experience_level: experienceLevel === "Any" ? "" : experienceLevel,
        sources: selectedSources.filter((s) => s !== "sample"),
        greenhouse_tokens: splitTokens(ghTokens),
        lever_tokens: splitTokens(leverTokens),
        include_sample: selectedSources.includes("sample"),
      });
      onResults(res.jobs, res.matches, res.source_statuses, res.warnings);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Job search failed.");
    } finally {
      setSearching(false);
    }
  };

  const handleAddManual = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setAddingManual(true);
    try {
      const res = await addManualJob({
        title: manualTitle,
        company: manualCompany,
        location: manualLocation,
        job_url: manualUrl,
        description: manualDesc,
        fetch_from_url: Boolean(manualUrl.trim() && !manualDesc.trim()),
      });
      onResults(res.jobs, res.matches, sourceStatuses, searchWarnings);
      setManualTitle("");
      setManualCompany("");
      setManualUrl("");
      setManualDesc("");
      setShowManual(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not add manual job.");
    } finally {
      setAddingManual(false);
    }
  };

  const rankedList: RankedJobMatch[] = useMemo(() => {
    const baseList: RankedJobMatch[] = matches
      ? [...matches.real_matches, ...matches.sample_matches].filter(
          (item) => item.match.score >= minScore
        )
      : jobs.map((job) => ({
          job,
          match: {
            job_id: job.job_id,
            score: 0,
            matched_required_skills: [],
            missing_required_skills: job.required_skills,
            matched_preferred_skills: [],
            related_skills: [],
            experience_fit: "Not scored",
            location_fit: "Not scored",
            role_fit: "Not scored",
            explanation: "Confirm your profile in Step 1 to see deterministic match scores.",
            warnings: [],
            data_completeness: 0,
          },
        }));

    return baseList.filter((item) => matchesExperienceClient(item.job, experienceLevel));
  }, [jobs, matches, minScore, experienceLevel]);

  return (
    <div className="space-y-6">
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-bold text-slate-900">Step 2: Find & Match Jobs</h2>
            <p className="mt-1 text-sm text-slate-600">
              Search multiple live job boards (India & remote) and see your skill match right away.
            </p>
          </div>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => setShowAdvanced((v) => !v)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              <SlidersHorizontal className="h-3.5 w-3.5" />
              Sources ({selectedSources.length})
            </button>
            <button
              type="button"
              onClick={() => setShowManual((v) => !v)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              <Plus className="h-3.5 w-3.5" />
              Add Job Manually
            </button>
          </div>
        </div>

        <form onSubmit={handleSearch} className="mt-5 space-y-4">
          <div className="grid gap-3 sm:grid-cols-12">
            <div className="sm:col-span-4">
              <label className="mb-1 block text-xs font-semibold text-slate-700">Role / Skills</label>
              <input
                type="text"
                value={keywords}
                onChange={(e) => setKeywords(e.target.value)}
                placeholder="e.g. software engineer, python, intern"
                className="w-full rounded-xl border border-slate-300 px-3.5 py-2 text-sm outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
              />
            </div>
            <div className="sm:col-span-3">
              <label className="mb-1 block text-xs font-semibold text-slate-700">Location</label>
              <input
                type="text"
                value={location}
                onChange={(e) => setLocation(e.target.value)}
                placeholder="India, Bengaluru, Remote..."
                className="w-full rounded-xl border border-slate-300 px-3.5 py-2 text-sm outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100"
              />
            </div>
            <div className="sm:col-span-3">
              <label className="mb-1 block text-xs font-semibold text-slate-700">Experience</label>
              <select
                value={experienceLevel}
                onChange={(e) => setExperienceLevel(e.target.value)}
                className="w-full rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-indigo-500"
              >
                {EXPERIENCE_OPTIONS.map((opt) => (
                  <option key={opt} value={opt}>
                    {opt}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex items-end sm:col-span-2">
              <button
                type="submit"
                disabled={searching}
                className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-2 text-sm font-semibold text-white shadow-xs transition hover:bg-indigo-700 disabled:opacity-50"
              >
                {searching ? <Loader2 className="h-4 w-4 animate-spin" /> : <Search className="h-4 w-4" />}
                {searching ? "Searching..." : "Find Jobs"}
              </button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className="font-medium text-slate-500">Quick location:</span>
            {["India", "Bengaluru", "Hyderabad", "Pune", "Remote", ""].map((chip) => {
              const label = chip || "All Locations";
              const active = location.trim().toLowerCase() === chip.toLowerCase();
              return (
                <button
                  key={label}
                  type="button"
                  onClick={() => setLocation(chip)}
                  className={`rounded-full px-2.5 py-1 font-medium transition ${
                    active
                      ? "bg-indigo-600 text-white"
                      : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                  }`}
                >
                  {label}
                </button>
              );
            })}
          </div>

          {showAdvanced && (
            <div className="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-4">
              <div className="text-xs font-bold uppercase tracking-wider text-slate-600">
                Enabled Job Sources
              </div>
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {SOURCE_ITEMS.map((item) => (
                  <label
                    key={item.id}
                    className="flex cursor-pointer items-center gap-2 rounded-lg bg-white px-3 py-2 text-xs font-medium text-slate-800 ring-1 ring-slate-200"
                  >
                    <input
                      type="checkbox"
                      checked={selectedSources.includes(item.id)}
                      onChange={() => toggleSource(item.id)}
                      className="rounded text-indigo-600"
                    />
                    <span>{item.label}</span>
                  </label>
                ))}
              </div>
              <div className="grid gap-3 pt-1 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Lever Company Tokens
                  </label>
                  <input
                    type="text"
                    value={leverTokens}
                    onChange={(e) => setLeverTokens(e.target.value)}
                    className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Greenhouse Board Tokens
                  </label>
                  <input
                    type="text"
                    value={ghTokens}
                    onChange={(e) => setGhTokens(e.target.value)}
                    className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs"
                  />
                </div>
              </div>
            </div>
          )}
        </form>

        {showManual && (
          <form
            onSubmit={handleAddManual}
            className="mt-4 space-y-3 rounded-xl border border-indigo-200 bg-indigo-50/40 p-4"
          >
            <div className="text-sm font-bold text-slate-900">Add a Specific Job Manually</div>
            <div className="grid gap-3 sm:grid-cols-4">
              <input
                type="text"
                required
                value={manualTitle}
                onChange={(e) => setManualTitle(e.target.value)}
                placeholder="Job Title *"
                className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs"
              />
              <input
                type="text"
                value={manualCompany}
                onChange={(e) => setManualCompany(e.target.value)}
                placeholder="Company"
                className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs"
              />
              <input
                type="text"
                value={manualLocation}
                onChange={(e) => setManualLocation(e.target.value)}
                placeholder="Location"
                className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs"
              />
              <input
                type="url"
                value={manualUrl}
                onChange={(e) => setManualUrl(e.target.value)}
                placeholder="Job URL (optional)"
                className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs"
              />
            </div>
            <textarea
              rows={3}
              value={manualDesc}
              onChange={(e) => setManualDesc(e.target.value)}
              placeholder="Paste job description here (or leave empty if a public URL is provided above)"
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setShowManual(false)}
                className="rounded-lg px-3 py-1.5 text-xs font-semibold text-slate-600 hover:bg-slate-200/60"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={addingManual}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                {addingManual && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                Save Job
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

        {sourceStatuses.length > 0 && (
          <div className="mt-4 flex flex-wrap gap-1.5">
            {sourceStatuses.map((s) => (
              <span
                key={s.source_label}
                className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                  s.success
                    ? s.fetched_count > 0
                      ? "bg-emerald-50 text-emerald-800 ring-1 ring-emerald-200"
                      : "bg-slate-100 text-slate-600"
                    : "bg-rose-50 text-rose-700 ring-1 ring-rose-200"
                }`}
                title={s.error_message || s.attribution_note || ""}
              >
                {s.source_label}: {s.success ? `${s.fetched_count}` : "unavailable"}
              </span>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h3 className="text-base font-bold text-slate-900">
            Matching Jobs ({rankedList.length})
          </h3>
          {matches && (
            <div className="flex items-center gap-2 text-xs text-slate-600">
              <span>Min Match: {minScore}%</span>
              <input
                type="range"
                min={0}
                max={90}
                step={5}
                value={minScore}
                onChange={(e) => setMinScore(Number(e.target.value))}
                className="accent-indigo-600"
              />
            </div>
          )}
        </div>

        {rankedList.length === 0 ? (
          <div className="rounded-2xl border border-dashed border-slate-300 bg-white p-10 text-center text-sm text-slate-500">
            Click <b>Find Jobs</b> above to load matching openings from Lever, Greenhouse, Remotive, Jobicy, and Himalayas.
          </div>
        ) : (
          <div className="grid gap-4">
            {rankedList.map(({ job, match }) => {
              const isExpanded = expandedJobId === job.job_id;
              return (
                <article
                  key={job.job_id}
                  className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs transition hover:border-indigo-200"
                >
                  <div className="flex flex-wrap items-start justify-between gap-4">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h4 className="text-base font-bold text-slate-900">{job.title}</h4>
                        <span className="rounded-full bg-slate-100 px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-slate-700">
                          {job.source}
                        </span>
                        {job.is_sample && (
                          <span className="rounded-full bg-amber-100 px-2.5 py-0.5 text-[11px] font-semibold text-amber-800">
                            SAMPLE
                          </span>
                        )}
                      </div>

                      <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-600">
                        <span className="inline-flex items-center gap-1 font-medium text-slate-800">
                          <Building2 className="h-3.5 w-3.5 text-slate-400" />
                          {job.company || "Company"}
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <MapPin className="h-3.5 w-3.5 text-slate-400" />
                          {job.location || "Location unspecified"}
                        </span>
                        {job.experience_requirement && (
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px]">
                            {job.experience_requirement}
                          </span>
                        )}
                      </div>
                    </div>

                    {matches && (
                      <div className="flex flex-col items-end">
                        <div
                          className={`rounded-xl px-3 py-1.5 text-sm font-bold ${
                            match.score >= 70
                              ? "bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200"
                              : match.score >= 45
                                ? "bg-indigo-50 text-indigo-700 ring-1 ring-indigo-200"
                                : "bg-slate-100 text-slate-700"
                          }`}
                        >
                          {match.score.toFixed(0)}% Match
                        </div>
                        <span className="mt-1 text-[11px] text-slate-500">
                          {match.experience_fit} • {match.location_fit}
                        </span>
                      </div>
                    )}
                  </div>

                  {(match.matched_required_skills.length > 0 ||
                    match.missing_required_skills.length > 0) && (
                    <div className="mt-3 flex flex-wrap gap-1.5">
                      {match.matched_required_skills.map((s) => (
                        <span
                          key={`m-${s}`}
                          className="rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-700 ring-1 ring-emerald-200/80"
                        >
                          ✓ {s}
                        </span>
                      ))}
                      {match.missing_required_skills.slice(0, 6).map((s) => (
                        <span
                          key={`miss-${s}`}
                          className="rounded-full bg-amber-50 px-2.5 py-0.5 text-xs font-medium text-amber-800 ring-1 ring-amber-200/80"
                        >
                          Missing: {s}
                        </span>
                      ))}
                    </div>
                  )}

                  {matches && (
                    <p className="mt-2.5 text-xs text-slate-600">{match.explanation}</p>
                  )}

                  {isExpanded && (
                    <div className="mt-3 max-h-64 overflow-y-auto whitespace-pre-wrap rounded-xl bg-slate-50 p-4 text-xs leading-relaxed text-slate-700 ring-1 ring-slate-200/70">
                      {job.description}
                    </div>
                  )}

                  <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 pt-3">
                    <div className="flex items-center gap-3">
                      <button
                        type="button"
                        onClick={() => setExpandedJobId(isExpanded ? null : job.job_id)}
                        className="inline-flex items-center gap-1 text-xs font-semibold text-slate-600 hover:text-slate-900"
                      >
                        {isExpanded ? (
                          <>
                            <ChevronUp className="h-3.5 w-3.5" /> Hide Description
                          </>
                        ) : (
                          <>
                            <ChevronDown className="h-3.5 w-3.5" /> Read Description
                          </>
                        )}
                      </button>
                      {job.job_url && (
                        <a
                          href={job.job_url}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 text-xs font-semibold text-indigo-600 hover:text-indigo-800"
                        >
                          View Original
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      )}
                    </div>

                    <button
                      type="button"
                      onClick={() => onSelectJobForDocs(job.job_id)}
                      className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-xs transition hover:bg-indigo-700"
                    >
                      Prepare Resume & Apply
                      <ArrowRight className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}
