import { compact } from "@/lb/format";

type DashboardPoolWindow = {
  id: string;
  kind: string;
  label: string;
  remainingPercent: number | null;
  usedPercent?: number | null;
  resetsAt: string | null;
  measuredAccounts?: number;
  source?: string | null;
  observedRequests?: number | null;
  observedTokens?: number | null;
};

function vendorName(provider: string): string {
  return provider.charAt(0).toUpperCase() + provider.slice(1);
}

export function seatUsageReason(provider: string, reason?: string | null): string {
  if (provider === "muse") return "usage based";
  const name = vendorName(provider);
  const reasons: Record<string, string> = {
    not_reported: `not reported by ${name}`,
    vendor_error: `${name} usage check failed`,
    vendor_parse: "usage reading failed",
    credential_unavailable: "usage login unavailable",
    auth_unsupported: "login can't read usage",
    not_collected: "not checked yet",
  };
  return reasons[reason ?? "not_reported"] ?? `not reported by ${name}`;
}

const CAP_REPORTER: Record<string, string> = { gemini: "Google" };

export function observedCountsText(
  provider: string,
  window: DashboardPoolWindow,
  reason: string | null | undefined,
  weekly: boolean,
): string | null {
  if (
    window.remainingPercent != null ||
    window.observedRequests == null ||
    reason !== "not_reported"
  )
    return null;
  const counts = `${compact(window.observedRequests)} requests · ${compact(window.observedTokens ?? 0)} tokens`;
  if (!weekly) return `5 hours: ${counts}`;
  return `No cap reported by ${CAP_REPORTER[provider] ?? vendorName(provider)} · 7 days: ${counts}`;
}

type PlanRung = { id: string; model: string; harness: string };
type PlanAccount = {
  pool: string;
  label: string;
  count: number;
  change: "add" | "drop" | "keep";
  delta: number;
  reason: string;
};
export type PlanLevel = {
  title: string;
  why: string;
  accounts: PlanAccount[];
  ladders: {
    implement?: PlanRung[];
    mechanical?: PlanRung[];
    explore?: PlanRung[];
    review?: PlanRung[];
  };
  risk: string;
};
export type AccountPlan = {
  generatedAt: string;
  recommended: "budget" | "balanced" | "unlimited";
  levels: { budget: PlanLevel; balanced: PlanLevel; unlimited: PlanLevel };
};

const MODEL_LABELS: Record<string, string> = {
  "grok-4.7-low": "Grok 4.7 low",
  "grok-4.7-medium": "Grok 4.7 medium",
  "gpt-6.1-sol": "GPT-6.1 Sol",
  "composer-2.5": "Composer 2.5",
  "swe-2": "SWE-2",
  "claude-sonnet-5-5": "Sonnet 5.5",
  "claude-opus-5-5": "Opus 5.5",
};

export function modelLabel(id: string): string {
  return MODEL_LABELS[id] ?? id;
}
