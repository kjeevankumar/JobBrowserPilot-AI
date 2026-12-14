export type StepId = 1 | 2 | 3 | 4;

export interface ExperienceItem {
  company: string;
  title: string;
  location?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  is_current?: boolean;
  responsibilities: string[];
}

export interface EducationItem {
  institution: string;
  degree?: string | null;
  field_of_study?: string | null;
  start_date?: string | null;
  end_date?: string | null;
}

export interface ProjectItem {
  name: string;
  description?: string | null;
  technologies: string[];
  url?: string | null;
}

export interface CandidateProfile {
  candidate_id: string;
  full_name?: string | null;
  email?: string | null;
  phone?: string | null;
  location?: string | null;
  target_role?: string | null;
  preferred_location?: string | null;
  experience_years?: number | null;
  skills: string[];
  technical_skills: string[];
  soft_skills: string[];
  education: EducationItem[];
  experience: ExperienceItem[];
  projects: ProjectItem[];
  certifications: string[];
  achievements: string[];
  source_resume_filename: string;
  extraction_warnings: string[];
  is_verified: boolean;
  verified_at?: string | null;
}

export interface JobPosting {
  job_id: string;
  title: string;
  company?: string | null;
  location?: string | null;
  description: string;
  required_skills: string[];
  preferred_skills: string[];
  experience_requirement?: string | null;
  job_url?: string | null;
  source: string;
  retrieved_at: string;
  is_sample: boolean;
}

export interface JobMatch {
  job_id: string;
  score: number;
  matched_required_skills: string[];
  missing_required_skills: string[];
  matched_preferred_skills: string[];
  related_skills: string[];
  experience_fit: string;
  location_fit: string;
  role_fit: string;
  explanation: string;
  warnings: string[];
  data_completeness: number;
}

export interface RankedJobMatch {
  job: JobPosting;
  match: JobMatch;
}

export interface MatchBatchResult {
  candidate_id: string;
  scoring_version: string;
  real_matches: RankedJobMatch[];
  sample_matches: RankedJobMatch[];
}

export interface SourceStatus {
  source: string;
  source_label: string;
  success: boolean;
  fetched_count: number;
  error_message?: string | null;
  attribution_note?: string | null;
}

export interface GeneratedDocuments {
  document_id: string;
  job_id: string;
  candidate_id?: string | null;
  cover_letter_path?: string | null;
  tailored_resume_path?: string | null;
  content_version: string;
  fact_check_warnings: string[];
  missing_information_warnings: string[];
  approval_status: "PENDING" | "APPROVED" | "REJECTED" | "NEEDS_EDITING" | "INVALIDATED";
  is_stale: boolean;
  stale_reason?: string | null;
}

export interface DocumentDraftRecord {
  documents: GeneratedDocuments;
  resume_draft: {
    summary: string;
    prioritized_skills: string[];
    experience_sections: {
      company: string;
      title: string;
      location?: string | null;
      start_date?: string | null;
      end_date?: string | null;
      is_current: boolean;
      bullets: string[];
    }[];
    project_sections: {
      name: string;
      technologies: string[];
      description?: string | null;
    }[];
    suggested_wording_notes: string[];
  };
  cover_letter_draft: {
    subject: string;
    paragraphs: string[];
    full_text: string;
  };
}

export interface ApprovalRecord {
  approval_id: string;
  workflow_id?: string | null;
  job_id: string;
  content_version: string;
  decision: string;
  reviewer_notes: string;
  invalidation_reason?: string | null;
  decided_at?: string | null;
}

export interface WorkflowState {
  workflow_id: string;
  current_stage: string;
  workflow_status: string;
  selected_job_id?: string | null;
  selected_document_version?: string | null;
  approval_granted: boolean;
  progress_percent: number;
  progress_message: string;
}

export interface TrackedApplication {
  application_id: string;
  candidate_id: string;
  job_id: string;
  job_title: string;
  company?: string | null;
  job_url?: string | null;
  job_source: string;
  is_sample: boolean;
  status: string;
  match_score?: number | null;
  approved_document_version?: string | null;
  submission_method: string;
  last_error_category?: string | null;
  last_error_message?: string | null;
  created_at: string;
  updated_at: string;
  history: {
    previous_status?: string | null;
    new_status: string;
    changed_by: string;
    note: string;
    changed_at: string;
  }[];
  attempts: {
    attempt_id: string;
    submission_method: string;
    result_status: string;
    provider_confirmation?: string | null;
    error_message?: string | null;
  }[];
}

export interface AppStateSnapshot {
  demo_mode: boolean;
  gemini_configured: boolean;
  gemini_model: string;
  preset_greenhouse_tokens: string[];
  preset_lever_tokens: string[];
  profile: CandidateProfile | null;
  jobs: JobPosting[];
  matches: MatchBatchResult | null;
  workflow: WorkflowState | null;
  selected_job_id: string | null;
  applications: TrackedApplication[];
  db_error?: string | null;
  source_statuses: SourceStatus[];
  search_warnings: string[];
}

export interface DocumentBundleResponse {
  success: boolean;
  fallback_used?: boolean;
  job: JobPosting;
  record: DocumentDraftRecord | null;
  approval: ApprovalRecord | null;
  workflow: WorkflowState | null;
  validation: {
    is_valid: boolean;
    reasons: string[];
  };
  error_message?: string;
  fact_check_warnings?: string[];
}
