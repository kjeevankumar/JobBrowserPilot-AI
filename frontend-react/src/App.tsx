import { useEffect, useState } from "react";
import { Loader2 } from "lucide-react";
import { cleanupSession, exitDemo, getState, loadDemo } from "./api";
import { Step1Resume } from "./components/Step1Resume";
import { Step2Jobs } from "./components/Step2Jobs";
import { Step3Documents } from "./components/Step3Documents";
import { Step4Apply } from "./components/Step4Apply";
import { StepperHeader } from "./components/StepperHeader";
import type { AppStateSnapshot, StepId } from "./types";

export function App() {
  const [state, setState] = useState<AppStateSnapshot | null>(null);
  const [step, setStep] = useState<StepId>(1);
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let mounted = true;
    getState()
      .then((snapshot) => {
        if (!mounted) return;
        setState(snapshot);
        if (snapshot.profile?.is_verified && snapshot.jobs.length === 0) {
          setStep(2);
        }
      })
      .catch((err) => {
        if (!mounted) return;
        setLoadError(err instanceof Error ? err.message : "Could not connect to JobPilot AI API.");
      });

    const handleCloseCleanup = () => {
      try {
        navigator.sendBeacon("/api/session/cleanup");
      } catch {
        // Ignore beacon errors on unload
      }
    };
    window.addEventListener("pagehide", handleCloseCleanup);
    return () => {
      mounted = false;
      window.removeEventListener("pagehide", handleCloseCleanup);
    };
  }, []);

  const handleToggleDemo = async () => {
    if (!state) return;
    setBusy(true);
    try {
      const res = state.demo_mode ? await exitDemo() : await loadDemo();
      setState(res.state);
      setStep(res.state.demo_mode ? 2 : 1);
    } finally {
      setBusy(false);
    }
  };

  const handleResetAll = async () => {
    setBusy(true);
    try {
      const fresh = await cleanupSession();
      setState(fresh);
      setStep(1);
    } finally {
      setBusy(false);
    }
  };

  if (loadError) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50 p-6">
        <div className="max-w-md rounded-2xl border border-rose-200 bg-white p-6 text-center shadow-sm">
          <h2 className="text-base font-bold text-slate-900">Backend API Offline</h2>
          <p className="mt-2 text-sm text-slate-600">{loadError}</p>
          <p className="mt-3 text-xs text-slate-500">
            Start the Python API server with <code>.\.venv\Scripts\python.exe api_server.py</code>
          </p>
        </div>
      </div>
    );
  }

  if (!state) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50 text-sm text-slate-500">
        <Loader2 className="mr-2 h-4 w-4 animate-spin" />
        Starting clean session...
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      <StepperHeader
        currentStep={step}
        onSelectStep={setStep}
        state={state}
        busy={busy}
        onToggleDemo={handleToggleDemo}
        onResetAll={handleResetAll}
      />

      <main className="mx-auto max-w-6xl px-4 py-6 sm:px-6">
        {step === 1 && (
          <Step1Resume
            profile={state.profile}
            geminiConfigured={state.gemini_configured}
            onProfileUpdated={(profile, nextState) => {
              if (nextState) {
                setState(nextState);
              } else {
                setState((prev) => (prev ? { ...prev, profile, matches: null } : prev));
              }
            }}
            onNext={() => setStep(2)}
          />
        )}

        {step === 2 && (
          <Step2Jobs
            profile={state.profile}
            jobs={state.jobs}
            matches={state.matches}
            presetGreenhouseTokens={state.preset_greenhouse_tokens}
            presetLeverTokens={state.preset_lever_tokens}
            sourceStatuses={state.source_statuses}
            searchWarnings={state.search_warnings}
            onResults={(jobs, matches, source_statuses, search_warnings) => {
              setState((prev) =>
                prev ? { ...prev, jobs, matches, source_statuses, search_warnings } : prev
              );
            }}
            onSelectJobForDocs={(jobId) => {
              setState((prev) => (prev ? { ...prev, selected_job_id: jobId } : prev));
              setStep(3);
            }}
          />
        )}

        {step === 3 && (
          <Step3Documents
            profile={state.profile}
            jobs={state.jobs}
            selectedJobId={state.selected_job_id}
            demoMode={state.demo_mode}
            geminiConfigured={state.gemini_configured}
            onJobChange={(jobId) =>
              setState((prev) => (prev ? { ...prev, selected_job_id: jobId } : prev))
            }
            onWorkflowUpdated={(wf) =>
              setState((prev) => (prev ? { ...prev, workflow: wf } : prev))
            }
            onBackToJobs={() => setStep(2)}
            onProceedToApply={() => setStep(4)}
          />
        )}

        {step === 4 && (
          <Step4Apply
            profile={state.profile}
            jobs={state.jobs}
            selectedJobId={state.selected_job_id}
            workflow={state.workflow}
            applications={state.applications}
            onSubmitted={(applications, workflow) =>
              setState((prev) => (prev ? { ...prev, applications, workflow } : prev))
            }
            onApplicationsUpdated={(applications) =>
              setState((prev) => (prev ? { ...prev, applications } : prev))
            }
            onBackToDocs={() => setStep(3)}
            onBackToJobs={() => setStep(2)}
          />
        )}
      </main>
    </div>
  );
}

export default App;
