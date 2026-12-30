export type Verdict = "PASS" | "WARN" | "FAIL";

export type CaseSummary = {
  id: string;
  client: string;
  campaign: string;
  question: string;
  budget_cents: number;
  allocated_cents: number;
  needs_review: boolean;
  verdict: Verdict | null;
};

export type Metric = { name: string; value: number | null; unit: string; status: string };
export type LimitMetric = Metric & { operator: string; limit: number; meets_limit: boolean | null };

export type Option = {
  scope_id: string;
  ad_id: string;
  placement: Record<string, string | null>;
  allocated_cents: number;
  cap_cents: number | null;
  exclusion: string | null;
  outcomes: number | null;
  spend_cents: number;
  primary: Metric;
  secondary: LimitMetric;
  gate: {
    state: "CLEARED" | "BLOCKED" | "REVIEW_REQUIRED" | null;
    requirement: string | null;
    reasons: string[];
    evidence: { source_id: string; detail: string }[];
  };
};

export type Ad = {
  copy: string | null;
  cta: string | null;
  brand: string;
  media: { url: string; kind: "image" | "video" }[];
};

export type Comparison = {
  status: "analyzed" | "proposed";
  comparison_id: string | null;
  arms: string[];
  varied: string[];
  held_fixed: string[];
  decision_rule?: string;
  isolated_change?: boolean;
  results?: { arm_id: string; ad_variant_ids: string[]; primary: Metric; secondary: LimitMetric }[];
  estimated_cost_usd?: number;
  available_for_test_usd?: number;
  fits_budget?: boolean;
  result_date?: string;
  result_deadline?: string;
  fits_deadline?: boolean;
};

export type CaseDetail = CaseSummary & {
  as_of: string;
  decision_deadline: string;
  objective: string;
  success_event: string;
  secondary: { metric: string; operator: string; limit_pct: number };
  options: Option[];
  ads: Record<string, Ad>;
  comparisons: Comparison[];
  creative: { ad_variant_id: string; element: string; reference: string; proposed_change: string; reason?: string }[];
  sources: { source_id: string; detail: string }[];
  rationale: string;
  brief: string;
  evaluation: Record<"evidence" | "reasoning" | "decision" | "overall", Verdict> & { reason: string } | null;
  verifiers_passed: boolean;
};

export async function get<T>(url: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(response.status === 404 ? "This case is not in the run." : "The local server did not answer.");
  return response.json();
}
