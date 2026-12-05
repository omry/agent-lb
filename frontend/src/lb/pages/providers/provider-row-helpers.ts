import type { z } from "zod";
import type { AccountSummarySchema } from "@/features/accounts/schemas";
import { usePrivacyStore } from "@/hooks/use-privacy";
import type { SeatAccount } from "../../api";
import { accountLabel } from "../../format";
import { vendorName } from "../../kit/provider-mark-helpers";

type Account = z.infer<typeof AccountSummarySchema>;

export const SEAT_VENDORS = ["cursor", "devin", "muse"];

export const accountName = (a: Account) => accountLabel(a, usePrivacyStore.getState().blurred);

export function seatStatus(a: SeatAccount) {
  if (a.status) return a.status;
  if (!a.enabled) return "paused";
  if (a.authOk === false) return "reauth_required";
  return a.ready ? "active" : "rate_limited";
}

export function seatName(a: SeatAccount) {
  return `${vendorName(a.vendor)} · ${a.planLabel || a.tier || "seat"}`;
}

function primaryWindow(a: SeatAccount) {
  const windows = a.quota?.windows ?? [];
  return windows.find((w) => w.id === a.quota?.primaryWindowId) ?? windows[0] ?? null;
}

export function seatSortKey(a: SeatAccount, sort: string) {
  const primary = primaryWindow(a);
  if (sort === "left") return -(primary?.remainingPercent ?? -1);
  return new Date(a.statusResetAt || primary?.resetsAt || "9999-01-01").getTime();
}
