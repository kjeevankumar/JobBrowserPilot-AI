import {
  CheckCircle2,
  Compass,
  FileCheck2,
  FileUp,
  RotateCcw,
  Search,
  Send,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import type { AppStateSnapshot, StepId } from "../types";

interface StepperHeaderProps {
  currentStep: StepId;
  onSelectStep: (step: StepId) => void;
  state: AppStateSnapshot;
  busy: boolean;
  onToggleDemo: () => void;
  onResetAll: () => void;
}

export function StepperHeader({
  currentStep,
  onSelectStep,
  state,
  busy,
  onToggleDemo,
  onResetAll,
}: StepperHeaderProps) {
  const profileReady = Boolean(state.profile?.is_verified);
  const jobsReady = state.jobs.length > 0;
  const approvedReady = Boolean(
    state.workflow?.approval_granted ||
      ["APPROVED", "READY_TO_SUBMIT", "SUBMISSION_OR_MANUAL_HANDOFF", "TRACK_APPLICATION", "COMPLETED"].includes(
        state.workflow?.current_stage ?? ""
      )
  );
  const appliedReady = state.applications.some((a) =>
    ["SUBMITTED", "MANUAL_SUBMISSION_REQUIRED", "INTERVIEW", "OFFER"].includes(a.status)
  );

  const steps: {
    id: StepId;
    label: string;
    sub: string;
    done: boolean;
    icon: typeof FileUp;
  }[] = [
    {
      id: 1,
      label: "1. Upload Resume",
      sub: profileReady ? state.profile?.full_name || "Verified" : state.profile ? "Confirm details" : "PDF / DOCX",
      done: profileReady,
      icon: FileUp,
    },
    {
      id: 2,
      label: "2. Find Jobs",
      sub: jobsReady ? `${state.jobs.length} jobs found` : "India & Global",
      done: jobsReady,
      icon: Search,
    },
    {
      id: 3,
      label: "3. Tailor & Approve",
      sub: approvedReady ? "Approved" : "Resume & Cover Letter",
      done: approvedReady,
      icon: FileCheck2,
    },
    {
      id: 4,
      label: "4. Apply & Track",
      sub: appliedReady ? `${state.applications.length} tracked` : "Confirm & Submit",
      done: appliedReady,
      icon: Send,
    },
  ];

  return (
    <header className="sticky top-0 z-30 border-b border-slate-200/80 bg-white/95 backdrop-blur">
      <div className="mx-auto max-w-6xl px-4 py-3 sm:px-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-indigo-600 text-white shadow-sm">
              <Compass className="h-5 w-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-base font-bold tracking-tight text-slate-900">JobPilot AI</h1>
                {state.demo_mode && (
                  <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-800">
                    DEMO MODE
                  </span>
                )}
              </div>
              <p className="text-xs text-slate-500">Simple 4-step job application assistant</p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <span
              className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700"
              title="Closing or refreshing the tab automatically cleans your session data"
            >
              <ShieldCheck className="h-3.5 w-3.5" />
              Auto-clean on close
            </span>

            <button
              type="button"
              disabled={busy}
              onClick={onToggleDemo}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
                state.demo_mode
                  ? "border-amber-300 bg-amber-50 text-amber-800 hover:bg-amber-100"
                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
              } disabled:opacity-50`}
            >
              <Sparkles className="h-3.5 w-3.5" />
              {state.demo_mode ? "Exit Demo" : "Try Demo"}
            </button>

            <button
              type="button"
              disabled={busy}
              onClick={onResetAll}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 transition hover:border-rose-200 hover:bg-rose-50 hover:text-rose-700 disabled:opacity-50"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              Clean & Reset
            </button>
          </div>
        </div>

        <nav aria-label="Workflow steps" className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-4">
          {steps.map((step) => {
            const Icon = step.icon;
            const active = currentStep === step.id;
            return (
              <button
                key={step.id}
                type="button"
                onClick={() => onSelectStep(step.id)}
                className={`flex items-center gap-2.5 rounded-xl border px-3 py-2 text-left transition ${
                  active
                    ? "border-indigo-600 bg-indigo-50/80 shadow-xs"
                    : step.done
                      ? "border-emerald-200 bg-emerald-50/50 hover:bg-emerald-50"
                      : "border-slate-200 bg-slate-50/60 hover:bg-slate-100/70"
                }`}
              >
                <div
                  className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-lg ${
                    active
                      ? "bg-indigo-600 text-white"
                      : step.done
                        ? "bg-emerald-600 text-white"
                        : "bg-white text-slate-500 ring-1 ring-slate-200"
                  }`}
                >
                  {step.done && !active ? <CheckCircle2 className="h-4 w-4" /> : <Icon className="h-4 w-4" />}
                </div>
                <div className="min-w-0">
                  <div className={`truncate text-xs font-semibold ${active ? "text-indigo-950" : "text-slate-800"}`}>
                    {step.label}
                  </div>
                  <div className="truncate text-[11px] text-slate-500">{step.sub}</div>
                </div>
              </button>
            );
          })}
        </nav>
      </div>
    </header>
  );
}
