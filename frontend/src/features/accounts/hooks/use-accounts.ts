import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import {
  checkAccountSubscription,
  consumeAccountResetCredit,
  deleteAccount,
  exportAccountAuth,
  importAccount,
  listAccounts,
  pauseAccount,
  reactivateAccount,
  probeAccount,
  setAccountAlias,
  updateAccount,
  updateAccountLimitWarmup,
  updateAccountRoutingPolicy,
  updateAccountSubscription,
} from "@/features/accounts/api";
import type { AccountRoutingPolicy, AccountSubscriptionLedger } from "@/features/accounts/schemas";

function invalidateAccountRelatedQueries(queryClient: ReturnType<typeof useQueryClient>, accountId?: string) {
  void queryClient.invalidateQueries({ queryKey: ["accounts", "list"] });
  void queryClient.invalidateQueries({ queryKey: ["accounts", "trends"] });
  void queryClient.invalidateQueries({ queryKey: ["dashboard", "overview"] });
  void queryClient.invalidateQueries({ queryKey: ["dashboard", "projections"] });
  if (accountId) {
    void queryClient.invalidateQueries({ queryKey: ["accounts", "trends", accountId] });
  }
}






function useAccountMutations() {
  const queryClient = useQueryClient();

  const importMutation = useMutation({
    mutationFn: importAccount,
    onSuccess: () => {
      toast.success("Account imported");
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Import failed");
    },
  });

  const pauseMutation = useMutation({
    mutationFn: pauseAccount,
    onSuccess: () => {
      toast.success("Account paused");
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Pause failed");
    },
  });

  const resumeMutation = useMutation({
    mutationFn: reactivateAccount,
    onSuccess: () => {
      toast.success("Account resumed");
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Resume failed");
    },
  });

  const setAliasMutation = useMutation({
    mutationFn: ({ accountId, alias }: { accountId: string; alias: string | null }) =>
      setAccountAlias(accountId, alias),
    onSuccess: () => {
      toast.success("Account alias updated");
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Alias update failed");
    },
  });

  const deleteMutation = useMutation({
    mutationFn: ({ accountId, deleteHistory }: { accountId: string; deleteHistory: boolean }) =>
      deleteAccount(accountId, deleteHistory),
    onSuccess: () => {
      toast.success("Account deleted");
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Delete failed");
    },
  });

  const probeMutation = useMutation({
    mutationFn: ({ accountId, model }: { accountId: string; model?: string }) =>
      probeAccount(accountId, model ? { model } : undefined),
    onSuccess: (_data, variables) => {
      toast.success("Account probed");
      invalidateAccountRelatedQueries(queryClient, variables.accountId);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Probe failed");
    },
  });






  const resetCreditMutation = useMutation({
    mutationFn: ({ accountId, creditId }: { accountId: string; creditId?: string }) =>
      consumeAccountResetCredit(accountId, creditId),
    onSuccess: (data, variables) => {
      if (data.status !== "redeemed") {
        if (data.code === "nothing_to_reset") {
          toast.info("Nothing to reset — credit stays banked");
        } else if (data.code === "no_credit") {
          toast.error("No banked reset credit on this account");
        } else {
          toast.error("Reset credit was not redeemed (" + data.code + ")");
        }
      } else if (data.windowsReset > 0) {
        toast.success(
          `Rate limits reset (${data.windowsReset} window${data.windowsReset === 1 ? "" : "s"})`,
        );
      } else {
        toast.success("Reset credit redeemed");
      }
      invalidateAccountRelatedQueries(queryClient, variables.accountId);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Reset-credit redemption failed");
    },
  });

  const limitWarmupMutation = useMutation({
    mutationFn: ({ accountId, enabled }: { accountId: string; enabled: boolean }) =>
      updateAccountLimitWarmup(accountId, enabled),
    onSuccess: (data) => {
      toast.success(data.enabled ? "Limit warm-up enabled" : "Limit warm-up disabled");
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Limit warm-up update failed");
    },
  });

  const routingPolicyMutation = useMutation({
    mutationFn: ({
      accountId,
      routingPolicy,
    }: {
      accountId: string;
      routingPolicy: AccountRoutingPolicy;
    }) => updateAccountRoutingPolicy(accountId, routingPolicy),
    onSuccess: (data) => {
      const label =
        data.routingPolicy === "normal" ? "normal" : data.routingPolicy.replace("_", "-");
      toast.success(`Account routing policy set to ${label}`);
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Routing policy update failed");
    },
  });

  const subscriptionMutation = useMutation({
    mutationFn: ({ accountId, payload }: { accountId: string; payload: AccountSubscriptionLedger }) =>
      updateAccountSubscription(accountId, payload),
    onSuccess: (_data, variables) => {
      toast.success("Subscription ledger updated");
      invalidateAccountRelatedQueries(queryClient, variables.accountId);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Subscription ledger update failed");
    },
  });

  const subscriptionCheckMutation = useMutation({
    mutationFn: checkAccountSubscription,
    onSuccess: (data, accountId) => {
      toast.success(data.working ? "Subscription active" : "Subscription still canceled");
      invalidateAccountRelatedQueries(queryClient, accountId);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Subscription check failed");
    },
  });

  const exportAuthMutation = useMutation({
    mutationFn: exportAccountAuth,
    onSuccess: () => {
      toast.success("Account exported");
    },
    onError: (error: Error) => {
      toast.error(error.message || "Export failed");
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({ accountId, securityWorkAuthorized }: { accountId: string; securityWorkAuthorized: boolean }) =>
      updateAccount(accountId, { securityWorkAuthorized }),
    onSuccess: () => {
      toast.success("Account updated");
      invalidateAccountRelatedQueries(queryClient);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Update failed");
    },
  });

  return {
    importMutation,
    pauseMutation,
    resumeMutation,
    setAliasMutation,
    deleteMutation,
    probeMutation,
    resetCreditMutation,
    exportAuthMutation,
    limitWarmupMutation,
    routingPolicyMutation,
    subscriptionMutation,
    subscriptionCheckMutation,
    updateMutation,
  };
}

export function useAccounts() {
  const accountsQuery = useQuery({
    queryKey: ["accounts", "list"],
    queryFn: listAccounts,
    select: (data) => data.accounts,
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });

  const mutations = useAccountMutations();

  return { accountsQuery, ...mutations };
}
