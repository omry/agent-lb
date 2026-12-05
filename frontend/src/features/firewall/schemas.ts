import { z } from "zod";

const FIREWALL_MODES = ["allow_all", "allowlist_active"] as const;

const FirewallModeSchema = z.enum(FIREWALL_MODES);

export const FirewallIpEntrySchema = z.object({
  ipAddress: z.string().min(1),
  createdAt: z.string().datetime({ offset: true }),
});

export const FirewallIpsResponseSchema = z.object({
  mode: FirewallModeSchema,
  entries: z.array(FirewallIpEntrySchema).default([]),
});

export const FirewallIpCreateRequestSchema = z.object({
  ipAddress: z.string().min(1),
});

export const FirewallDeleteResponseSchema = z.object({
  status: z.string().min(1),
});
