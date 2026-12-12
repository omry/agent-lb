import { z } from "zod";

export type AccountProvider =
  | "openai"
  | "anthropic"
  | "gemini"
  | "glm"
  | "kimi"
  | "openrouter"
  | "abliteration";

const AccountProviderSchema = z.enum([
  "openai",
  "anthropic",
  "gemini",
  "glm",
  "kimi",
  "openrouter",
  "abliteration",
]);

const AccountUsageSchema = z.object({
  primaryRemainingPercent: z.number().nullable(),
  secondaryRemainingPercent: z.number().nullable(),
  monthlyRemainingPercent: z.number().nullable().optional(),
});

const AccountRequestUsageSchema = z.object({
  requestCount: z.number().int().nonnegative(),
  totalTokens: z.number().int().nonnegative(),
  cachedInputTokens: z.number().int().nonnegative(),
  cacheCreationTokens: z.number().int().nonnegative().optional(),
  cacheReadTokens: z.number().int().nonnegative().optional(),
  totalCostUsd: z.number().nonnegative(),
});

const AccountTokenStatusSchema = z.object({
  expiresAt: z.string().datetime({ offset: true }).nullable().optional(),
  state: z.string().nullable().optional(),
});

const AccountAuthSchema = z.object({
  access: AccountTokenStatusSchema.nullable().optional(),
  refresh: AccountTokenStatusSchema.nullable().optional(),
  idToken: AccountTokenStatusSchema.nullable().optional(),
});

const AccountLimitWarmupStatusSchema = z.object({
  window: z.enum(["primary", "secondary"]).or(z.string()),
  resetAt: z.number().int(),
  status: z.string(),
  model: z.string(),
  attemptedAt: z.string().datetime({ offset: true }),
  completedAt: z.string().datetime({ offset: true }).nullable().optional(),
  errorCode: z.string().nullable().optional(),
  errorMessage: z.string().nullable().optional(),
});

const AccountAdditionalWindowSchema = z.object({
  usedPercent: z.number(),
  resetAt: z.number().nullable().optional(),
  windowMinutes: z.number().nullable().optional(),
});

const AccountAdditionalQuotaSchema = z.object({
  quotaKey: z.string().nullable().optional(),
  limitName: z.string(),
  meteredFeature: z.string(),
  displayLabel: z.string().nullable().optional(),
  routingPolicy: z.enum(["inherit", "normal", "burn_first", "preserve"]).nullable().optional(),
  primaryWindow: AccountAdditionalWindowSchema.nullable().optional(),
  secondaryWindow: AccountAdditionalWindowSchema.nullable().optional(),
});

const AccountSubscriptionStatusSchema = z.enum([
  "active",
  "pause_pending",
  "paused",
  "canceled",
]);

const AccountSubscriptionLedgerSchema = z.object({
  status: AccountSubscriptionStatusSchema.nullable().optional(),
  nextChargeAt: z.string().datetime({ offset: true }).nullable().optional(),
  currentPeriodEndAt: z.string().datetime({ offset: true }).nullable().optional(),
  amount: z.number().nonnegative().nullable().optional(),
  currency: z.string().length(3).nullable().optional(),
  lastVerifiedAt: z.string().datetime({ offset: true }).nullable().optional(),
  notes: z.string().max(2000).nullable().optional(),
});

export const AccountSummarySchema = z.object({
  accountId: z.string(),
  provider: AccountProviderSchema.optional(),
  email: z.string(),
  lastRefreshAt: z.string().nullable().optional(),
  createdAt: z.string().nullable().optional(),
  addedAt: z.string().nullable().optional(),
  alias: z.string().nullable().optional(),
  displayName: z.string(),
  workspaceId: z.string().nullable().optional(),
  workspaceLabel: z.string().nullable().optional(),
  seatType: z.string().nullable().optional(),
  planType: z.string(),
  routingPolicy: z.enum(["normal", "burn_first", "preserve"]).optional(),
  status: z.string(),
  warmupUntil: z.string().datetime({ offset: true }).nullable().optional(),
  warmupStatus: z.string().nullable().optional(),
  securityWorkAuthorized: z.boolean().optional(),
  usage: AccountUsageSchema.nullable().optional(),
  resetAtPrimary: z.string().datetime({ offset: true }).nullable().optional(),
  resetAtSecondary: z.string().datetime({ offset: true }).nullable().optional(),
  resetAtMonthly: z.string().datetime({ offset: true }).nullable().optional(),
  rateLimitResetAt: z.string().datetime({ offset: true }).nullable().optional(),
  windowMinutesPrimary: z.number().nullable().optional(),
  windowMinutesSecondary: z.number().nullable().optional(),
  windowMinutesMonthly: z.number().nullable().optional(),
  capacityCreditsPrimary: z.number().nullable().optional(),
  remainingCreditsPrimary: z.number().nullable().optional(),
  capacityCreditsSecondary: z.number().nullable().optional(),
  remainingCreditsSecondary: z.number().nullable().optional(),
  capacityCreditsMonthly: z.number().nullable().optional(),
  remainingCreditsMonthly: z.number().nullable().optional(),
  creditsHas: z.boolean().nullable().optional(),
  creditsUnlimited: z.boolean().nullable().optional(),
  creditsBalance: z.number().nullable().optional(),
  requestUsage: AccountRequestUsageSchema.nullable().optional(),
  auth: AccountAuthSchema.nullable().optional(),
  subscription: AccountSubscriptionLedgerSchema.nullable().optional(),
  additionalQuotas: z.array(AccountAdditionalQuotaSchema).default([]),
  fableEligible: z.boolean().nullable().optional(),
  resetCreditsAvailable: z.number().int().nullable().optional(),
  limitWarmupEnabled: z.boolean().default(false),
  limitWarmup: AccountLimitWarmupStatusSchema.nullable().optional(),
  isEmailDuplicate: z.boolean().optional(),
  ownerInstance: z.string().nullable().optional(),
  isLocallyOwned: z.boolean().optional(),
  problems: z.array(z.object({ code: z.string(), message: z.string() })).default([]),
});

export const AccountsResponseSchema = z.object({
  accounts: z.array(AccountSummarySchema),
});

export const AccountImportResponseSchema = z.object({
  accountId: z.string(),
  email: z.string(),
  workspaceId: z.string().nullable().optional(),
  workspaceLabel: z.string().nullable().optional(),
  seatType: z.string().nullable().optional(),
  planType: z.string(),
  status: z.string(),
});

const OpenCodeOAuthAuthSchema = z.object({
  type: z.literal("oauth"),
  refresh: z.string(),
  access: z.string(),
  expires: z.number().int().nonnegative(),
  accountId: z.string().nullable().optional(),
});

const OpenCodeAuthJsonSchema = z.object({
  openai: OpenCodeOAuthAuthSchema,
});

const AccountOpenCodeAuthExportAccountSchema = z.object({
  accountId: z.string(),
  chatgptAccountId: z.string().nullable().optional(),
  email: z.string(),
});

const CodexAuthTokensSchema = z.object({
  id_token: z.string(),
  access_token: z.string(),
  refresh_token: z.string(),
  account_id: z.string().nullable().optional(),
});

const CodexAuthJsonSchema = z.object({
  auth_mode: z.string(),
  OPENAI_API_KEY: z.string().nullable().optional(),
  tokens: CodexAuthTokensSchema,
  last_refresh: z.string(),
});

const AccountAuthExportTokensSchema = z.object({
  idToken: z.string(),
  accessToken: z.string(),
  refreshToken: z.string(),
  expiresAtMs: z.number().int().nonnegative(),
});

export const AccountAuthExportResponseSchema = z.object({
  filename: z.string(),
  account: AccountOpenCodeAuthExportAccountSchema,
  tokens: AccountAuthExportTokensSchema,
  codexAuthJson: CodexAuthJsonSchema,
  opencodeAuthJson: OpenCodeAuthJsonSchema,
});

export const AccountActionResponseSchema = z.object({
  status: z.string(),
});

export const AccountProbeRequestSchema = z.object({
  model: z.string().min(1).optional(),
});

export const AccountProbeResponseSchema = z.object({
  status: z.string(),
  accountId: z.string(),
  probeStatusCode: z.number().int().nullable(),
  primaryUsedPercentBefore: z.number().nullable(),
  primaryUsedPercentAfter: z.number().nullable(),
  secondaryUsedPercentBefore: z.number().nullable(),
  secondaryUsedPercentAfter: z.number().nullable(),
  accountStatusBefore: z.string(),
  accountStatusAfter: z.string(),
});

export const AccountResetCreditConsumeRequestSchema = z.object({
  creditId: z.string().min(1).optional(),
});

export const AccountResetCreditConsumeResponseSchema = z.object({
  status: z.string(),
  accountId: z.string(),
  code: z.string(),
  windowsReset: z.number().int(),
  primaryUsedPercentBefore: z.number().nullable().optional(),
  primaryUsedPercentAfter: z.number().nullable().optional(),
  secondaryUsedPercentBefore: z.number().nullable().optional(),
  secondaryUsedPercentAfter: z.number().nullable().optional(),
});

const AccountRoutingPolicySchema = z.enum(["normal", "burn_first", "preserve"]);

export const AccountAliasRequestSchema = z.object({
  alias: z.string().max(255).nullable(),
});

export const AccountAliasResponseSchema = z.object({
  accountId: z.string(),
  alias: z.string().nullable(),
});

export const AccountLimitWarmupUpdateRequestSchema = z.object({
  enabled: z.boolean(),
});

export const AccountLimitWarmupUpdateResponseSchema = z.object({
  status: z.string(),
  enabled: z.boolean(),
});

export const AccountRoutingPolicyUpdateRequestSchema = z.object({
  routingPolicy: AccountRoutingPolicySchema,
});

export const AccountRoutingPolicyUpdateResponseSchema = z.object({
  accountId: z.string(),
  routingPolicy: AccountRoutingPolicySchema,
});

export const AccountSubscriptionUpdateRequestSchema = AccountSubscriptionLedgerSchema;

export const AccountSubscriptionUpdateResponseSchema = z.object({
  accountId: z.string(),
  subscription: AccountSubscriptionLedgerSchema.nullable().optional(),
});

export const AccountSubscriptionCheckResponseSchema = z.object({
  status: z.string(),
  accountId: z.string(),
  working: z.boolean(),
  probeStatusCode: z.number().int(),
  subscription: AccountSubscriptionLedgerSchema.nullable().optional(),
  message: z.string().nullable().optional(),
});

export const AccountUpdateRequestSchema = z.object({
  securityWorkAuthorized: z.boolean().optional(),
});

export const OauthStartRequestSchema = z.object({
  provider: AccountProviderSchema.default("openai"),
  forceMethod: z.string().optional(),
  expectedAccountId: z.string().min(1).max(200).optional(),
  callbackUrl: z.string().max(2048).optional(),
});

export const OauthConfigResponseSchema = z.object({
  callbackUrl: z.string(),
});

export const OauthStartResponseSchema = z.object({
  provider: AccountProviderSchema.optional(),
  flowId: z.string().nullable().optional(),
  method: z.string(),
  authorizationUrl: z.string().nullable(),
  callbackUrl: z.string().nullable(),
  verificationUrl: z.string().nullable(),
  userCode: z.string().nullable(),
  deviceAuthId: z.string().nullable(),
  intervalSeconds: z.number().nullable(),
  expiresInSeconds: z.number().nullable(),
  expectedAccountId: z.string().nullable().optional(),
});

export const OauthStatusResponseSchema = z.object({
  status: z.string(),
  errorMessage: z.string().nullable(),
  probeStatusCode: z.number().int().nullable().optional(),
});

export const OauthCompleteRequestSchema = z.object({
  flowId: z.string().optional(),
  deviceAuthId: z.string().optional(),
  userCode: z.string().optional(),
});

export const OauthCompleteResponseSchema = z.object({
  status: z.string(),
});

export const ManualOauthCallbackRequestSchema = z.object({
  callbackUrl: z.string(),
  flowId: z.string().optional(),
});

export const ManualOauthCallbackResponseSchema = z.object({
  status: z.string(),
  errorMessage: z.string().nullable(),
  probeStatusCode: z.number().int().nullable().optional(),
});

export const OAuthStateSchema = z.object({
  provider: AccountProviderSchema.default("openai"),
  flowId: z.string().nullable().optional(),
  status: z.enum(["idle", "starting", "pending", "success", "error"]),
  method: z.enum(["browser", "device"]).nullable(),
  authorizationUrl: z.string().nullable(),
  callbackUrl: z.string().nullable(),
  verificationUrl: z.string().nullable(),
  userCode: z.string().nullable(),
  deviceAuthId: z.string().nullable(),
  intervalSeconds: z.number().nullable(),
  expiresInSeconds: z.number().nullable(),
  errorMessage: z.string().nullable(),
  probeStatusCode: z.number().int().nullable().optional(),
});

export type AccountSummary = z.infer<typeof AccountSummarySchema>;
export type AccountRoutingPolicy = z.infer<typeof AccountRoutingPolicySchema>;
export type AccountSubscriptionLedger = z.infer<typeof AccountSubscriptionLedgerSchema>;

export type AccountAuthExportResponse = z.infer<typeof AccountAuthExportResponseSchema>;
export type OAuthState = z.infer<typeof OAuthStateSchema>;
