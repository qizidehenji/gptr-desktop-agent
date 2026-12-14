export type TaskStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";

export interface CitationVerdict {
  url: string;
  verdict: string;
  confidence: number;
  reason: string;
  evidence: string | null;
}

export interface FactCheckClaim {
  id: number;
  claim: string;
  verdict: string;
  citations: CitationVerdict[];
}

export interface FactCheckSummary {
  total_claims_in_report: number;
  checked_claims: number;
  skipped_claims: number;
  citation_judgements: number;
  supported: number;
  partial: number;
  unsupported: number;
  unverifiable: number;
  claims_fully_supported: number;
  claims_needing_review: number[];
  support_rate: number;
  avg_confidence: number;
  model: string;
  max_claims: number;
  cost_usd: number;
  elapsed_ms: number;
}

export interface FactCheckResult {
  summary: FactCheckSummary;
  claims: FactCheckClaim[];
}

export interface Task {
  id: string;
  query: string;
  report_type: string;
  report_source: string;
  tone: string;
  config: Record<string, any>;
  status: TaskStatus;
  stage: string | null;
  progress: number;
  error: string | null;
  result_report_id: string | null;
  sources: string[];
  attempts: number;
  max_attempts: number;
  timeout_s: number | null;
  budget_usd: number | null;
  cost_usd: number;
  step_costs: Record<string, number>;
  fact_check: FactCheckResult | null;
  created_at: number;
  updated_at: number;
  started_at: number | null;
  finished_at: number | null;
}

export interface TaskEvent {
  seq: number;
  task_id: string;
  type: string;
  payload: Record<string, any>;
  created_at: number;
}

export interface StoredReport {
  id: string;
  question: string | null;
  answer: string | null;
  timestamp?: number;
}

export interface HistoryEntry {
  task_id: string;
  query: string;
  status: string;
  task: Task;
  report: StoredReport | null;
  saved_at: number;
}

export interface NewTaskPayload {
  query: string;
  report_type: string;
  report_source: string;
  tone: string;
  budget_usd: number | null;
  max_attempts: number;
  fact_check: boolean;
}
