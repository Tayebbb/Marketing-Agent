import type { CaseDetail, LimitMetric, Metric, Option } from "./api";

export const usd = (cents: number) =>
  (cents / 100).toLocaleString("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: cents % 100 ? 2 : 0,
  });

export const day = (iso: string) =>
  new Date(`${iso}T00:00:00`).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });

export const words = (key: string) => key.replaceAll("_", " ");
export const sentence = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

/** Metric keys become words. Record IDs such as ad_98 stay exact, so they match the sources. */
export const readable = (text: string) =>
  text.replace(/\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/g, (key) => (/_\d+$/.test(key) ? key : words(key))).replaceAll("<=", "≤").replaceAll(">=", "≥");

export function decision(allocated: number, budget: number) {
  if (allocated === 0) return `Hold the full ${usd(budget)}`;
  if (allocated === budget) return `Fund the full ${usd(budget)}`;
  return `Fund ${usd(allocated)} of ${usd(budget)}`;
}

const limitWords = (operator: string) => (operator === "<=" ? "at or below" : "at or above");

export function goal(item: CaseDetail) {
  const event = words(item.success_event);
  const aim =
    { cost_per_outcome: `Lowest cost per ${event}`, net_value: `Highest net value from ${event}` }[item.objective] ??
    `Most confirmed outcomes, counted as ${event}`;
  const { metric, operator, limit_pct } = item.secondary;
  return `${aim}, keeping ${words(metric)} ${limitWords(operator)} ${limit_pct}%.`;
}

export const metricLabel = (name: string) =>
  ({ cost_per_outcome: "Cost per outcome", net_value: "Net value", max_confirmed_outcomes: "Outcomes" })[name] ??
  sentence(words(name));

export function metricValue(metric: Metric) {
  if (metric.value === null || metric.status !== "confirmed") return sentence(metric.status);
  if (metric.unit === "USD") return metric.value.toLocaleString("en-US", { style: "currency", currency: "USD" });
  return metric.unit === "percent" ? `${metric.value}%` : metric.value.toLocaleString("en-US");
}

export const limitText = (metric: LimitMetric) => `${metric.operator === "<=" ? "max" : "min"} ${metric.limit}%`;

export function placement(option: Option) {
  const { country, region, channel, device, os, age_band, language, audience } = option.placement;
  return {
    where: [region, country].filter(Boolean).join(", "),
    how: [channel && sentence(words(channel)), device, os, age_band && `ages ${age_band}`, language].filter(Boolean).join(" · "),
    who: audience ?? "",
  };
}

export function outcome(option: Option): { tone: "good" | "warn" | "bad" | "quiet"; text: string } {
  switch (option.exclusion) {
    case null:
      return option.allocated_cents
        ? { tone: "good", text: "Funded" }
        : { tone: "quiet", text: "Eligible, not selected" };
    case "secondary_limit_failed":
      return { tone: "bad", text: `Misses the ${option.secondary.limit}% limit` };
    case "creative_blocked":
      return { tone: "bad", text: "Creative breaks a placement rule" };
    case "creative_unknown":
      return { tone: "warn", text: "Creative needs review" };
    case "zero_cap":
      return { tone: "quiet", text: "No spend capacity" };
    case "primary_pending":
      return { tone: "quiet", text: "Outcomes still pending" };
    case "secondary_pending":
      return { tone: "quiet", text: "Limit metric still pending" };
    case "primary_unavailable":
      return { tone: "quiet", text: "No outcome report" };
    case "nonpositive_net_value":
      return { tone: "bad", text: "Does not return its cost" };
    default:
      return { tone: "quiet", text: sentence(words(option.exclusion)) };
  }
}
