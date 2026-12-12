import { del, get, patch, post, put } from "@/lib/api-client";

import {
  AccountActionResponseSchema,
  AccountAliasRequestSchema,
  AccountAliasResponseSchema,
  AccountAuthExportResponseSchema,
  AccountImportResponseSchema,
  AccountLimitWarmupUpdateRequestSchema,
  AccountLimitWarmupUpdateResponseSchema,
  AccountUpdateRequestSchema,
  AccountsResponseSchema,
  AccountRoutingPolicyUpdateRequestSchema,
  AccountRoutingPolicyUpdateResponseSchema,
  AccountSubscriptionCheckResponseSchema,
  AccountSubscriptionUpdateRequestSchema,
  AccountSubscriptionUpdateResponseSchema,
  AccountProbeRequestSchema,
  AccountProbeResponseSchema,
  AccountResetCreditConsumeRequestSchema,
  AccountResetCreditConsumeResponseSchema,
  ManualOauthCallbackRequestSchema,
  ManualOauthCallbackResponseSchema,
  OauthCompleteRequestSchema,
  OauthCompleteResponseSchema,
  OauthConfigResponseSchema,
  OauthStartRequestSchema,
  OauthStartResponseSchema,
  OauthStatusResponseSchema,
} from "@/features/accounts/schemas";
import type { AccountRoutingPolicy } from "@/features/accounts/schemas";

const ACCOUNTS_BASE_PATH = "/api/accounts";
const OAUTH_BASE_PATH = "/api/oauth";

export function listAccounts() {


  return get(`${ACCOUNTS_BASE_PATH}?fresh=1`, AccountsResponseSchema);
}

export function importAccount(file: File) {
  const formData = new FormData();
  formData.append("auth_json", file);
  return post(`${ACCOUNTS_BASE_PATH}/import`, AccountImportResponseSchema, {
    body: formData,
  });
}

export function pauseAccount(accountId: string) {
  return post(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/pause`,
    AccountActionResponseSchema,
  );
}

export function reactivateAccount(accountId: string) {
  return post(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/reactivate`,
    AccountActionResponseSchema,
  );
}

export function setAccountAlias(accountId: string, alias: string | null) {
  const validated = AccountAliasRequestSchema.parse({ alias });
  return put(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/alias`,
    AccountAliasResponseSchema,
    { body: validated },
  );
}

export function updateAccount(accountId: string, payload: unknown) {
  const validated = AccountUpdateRequestSchema.parse(payload);
  return patch(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}`,
    AccountActionResponseSchema,
    { body: validated },
  );
}

export function updateAccountLimitWarmup(accountId: string, enabled: boolean) {
  const payload = AccountLimitWarmupUpdateRequestSchema.parse({ enabled });
  return put(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/limit-warmup`,
    AccountLimitWarmupUpdateResponseSchema,
    { body: payload },
  );
}

export function updateAccountRoutingPolicy(
  accountId: string,
  routingPolicy: AccountRoutingPolicy,
) {
  const payload = AccountRoutingPolicyUpdateRequestSchema.parse({
    routingPolicy,
  });
  return put(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/routing-policy`,
    AccountRoutingPolicyUpdateResponseSchema,
    { body: payload },
  );
}

export function updateAccountSubscription(accountId: string, payload: unknown) {
  const validated = AccountSubscriptionUpdateRequestSchema.parse(payload);
  return put(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/subscription`,
    AccountSubscriptionUpdateResponseSchema,
    { body: validated },
  );
}

export function checkAccountSubscription(accountId: string) {
  return post(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/subscription/check`,
    AccountSubscriptionCheckResponseSchema,
  );
}

export function probeAccount(accountId: string, payload?: unknown) {
  const validated =
    payload === undefined
      ? undefined
      : AccountProbeRequestSchema.parse(payload);
  return post(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/probe`,
    AccountProbeResponseSchema,
    validated ? { body: validated } : undefined,
  );
}






export function consumeAccountResetCredit(
  accountId: string,
  creditId?: string,
) {
  const validated = AccountResetCreditConsumeRequestSchema.parse(
    creditId ? { creditId } : {},
  );
  return post(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/rate-limit-reset-credits/consume`,
    AccountResetCreditConsumeResponseSchema,
    { body: validated },
  );
}

export function exportAccountAuth(accountId: string) {
  return post(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}/export/auth`,
    AccountAuthExportResponseSchema,
  );
}

export function deleteAccount(accountId: string, deleteHistory = false) {
  const qs = deleteHistory ? "?delete_history=true" : "";
  return del(
    `${ACCOUNTS_BASE_PATH}/${encodeURIComponent(accountId)}${qs}`,
    AccountActionResponseSchema,
  );
}

export function getOauthConfig(provider: "openai" | "gemini" = "openai") {
  return get(`${OAUTH_BASE_PATH}/config?provider=${provider}`, OauthConfigResponseSchema);
}

export function startOauth(payload: unknown) {
  const validated = OauthStartRequestSchema.parse(payload);
  return post(`${OAUTH_BASE_PATH}/start`, OauthStartResponseSchema, {
    body: validated,
  });
}

export function getOauthStatus(flowId?: string) {
  const query = flowId ? `?flowId=${encodeURIComponent(flowId)}` : "";
  return get(`${OAUTH_BASE_PATH}/status${query}`, OauthStatusResponseSchema);
}

export function completeOauth(payload?: unknown) {
  const validated = OauthCompleteRequestSchema.parse(payload ?? {});
  return post(`${OAUTH_BASE_PATH}/complete`, OauthCompleteResponseSchema, {
    body: validated,
  });
}

export function submitManualOauthCallback(payload: unknown) {
  const validated = ManualOauthCallbackRequestSchema.parse(payload);
  return post(
    `${OAUTH_BASE_PATH}/manual-callback`,
    ManualOauthCallbackResponseSchema,
    {
      body: validated,
    },
  );
}
