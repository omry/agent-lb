import { useCallback, useEffect, useRef, useState } from "react";

import {
  completeOauth,
  getOauthStatus,
  startOauth,
  submitManualOauthCallback,
} from "@/features/accounts/api";
import {
  OAuthStateSchema,
  type AccountProvider,
  type OAuthState,
} from "@/features/accounts/schemas";

const INITIAL_OAUTH_STATE: OAuthState = OAuthStateSchema.parse({
  provider: "openai",
  flowId: null,
  status: "idle",
  method: null,
  authorizationUrl: null,
  callbackUrl: null,
  verificationUrl: null,
  userCode: null,
  deviceAuthId: null,
  intervalSeconds: null,
  expiresInSeconds: null,
  errorMessage: null,
});

function isExpectedAuthorizationUrl(provider: AccountProvider, authorizationUrl: string | null): boolean {
  if (provider !== "anthropic" || !authorizationUrl) {
    return true;
  }
  try {
    const hostname = new URL(authorizationUrl).hostname;
    return hostname === "claude.com"
      || hostname.endsWith(".claude.com")
      || hostname === "claude.ai"
      || hostname.endsWith(".claude.ai");
  } catch {
    return false;
  }
}

export function useOauth() {
  const [state, setState] = useState<OAuthState>(INITIAL_OAUTH_STATE);
  const pollTimerRef = useRef<number | null>(null);
  const countdownTimerRef = useRef<number | null>(null);
  const pollingFlow = useRef<string | null>(null);

  const clearPollTimer = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const clearCountdownTimer = useCallback(() => {
    if (countdownTimerRef.current !== null) {
      window.clearInterval(countdownTimerRef.current);
      countdownTimerRef.current = null;
    }
  }, []);

  const reset = useCallback(() => {
    clearPollTimer();
    clearCountdownTimer();
    setState(INITIAL_OAUTH_STATE);
  }, [clearCountdownTimer, clearPollTimer]);

  const poll = useCallback(async () => {
    const flowId = state.flowId;
    const requestKey = flowId ?? "latest";
    if (pollingFlow.current === requestKey) return;
    pollingFlow.current = requestKey;
    try {
      const status = await getOauthStatus(flowId ?? undefined);
      setState((prev) =>
        prev.flowId !== flowId || prev.status !== "pending" ? prev : OAuthStateSchema.parse({
          ...prev,
          status:
            status.status === "success"
              ? "success"
              : status.status === "error"
                ? "error"
                : "pending",
          errorMessage: status.errorMessage,
          probeStatusCode: status.probeStatusCode,
        }),
      );
    } catch {
      return;
    } finally {
      if (pollingFlow.current === requestKey) pollingFlow.current = null;
    }
  }, [state.flowId]);

  const start = useCallback(async (
    forceMethod?: "browser" | "device",
    provider: AccountProvider = "openai",
    expectedAccountId?: string,
    callbackUrl?: string,
  ) => {
    clearPollTimer();
    clearCountdownTimer();
    setState({ ...INITIAL_OAUTH_STATE, provider, status: "starting" });

    try {
      const response = await startOauth({ forceMethod, provider, expectedAccountId, callbackUrl });
      if (expectedAccountId && (!response.flowId || response.expectedAccountId !== expectedAccountId)) {
        throw new Error("The server did not bind this sign-in to the requested account.");
      }
      const resolvedProvider = response.provider ?? provider;
      if (!isExpectedAuthorizationUrl(resolvedProvider, response.authorizationUrl)) {
        throw new Error("Anthropic OAuth is not available from this backend yet.");
      }
      const nextState = OAuthStateSchema.parse({
        provider: resolvedProvider,
        flowId: response.flowId ?? null,
        status: "pending",
        method: response.method === "device" ? "device" : "browser",
        authorizationUrl: response.authorizationUrl,
        callbackUrl: response.callbackUrl,
        verificationUrl: response.verificationUrl,
        userCode: response.userCode,
        deviceAuthId: response.deviceAuthId,
        intervalSeconds: response.intervalSeconds ?? (expectedAccountId ? 2 : null),
        expiresInSeconds: response.expiresInSeconds,
        errorMessage: null,
      });
      setState(nextState);

      if (
        nextState.method === "device"
        && nextState.deviceAuthId
        && nextState.userCode
      ) {
        await completeOauth({
          ...(nextState.flowId ? { flowId: nextState.flowId } : {}),
          deviceAuthId: nextState.deviceAuthId,
          userCode: nextState.userCode,
        });
      }

      return nextState;
    } catch (error) {
      const message = error instanceof Error ? error.message : "Failed to start OAuth";
      setState((prev) =>
        OAuthStateSchema.parse({
          ...prev,
          provider,
          status: "error",
          errorMessage: message,
        }),
      );
      throw error;
    }
  }, [clearCountdownTimer, clearPollTimer]);

  const complete = useCallback(async () => {
    try {
      await completeOauth({
        ...(state.flowId ? { flowId: state.flowId } : {}),
        deviceAuthId: state.deviceAuthId ?? undefined,
        userCode: state.userCode ?? undefined,
      });
      setState((prev) =>
        OAuthStateSchema.parse({
          ...prev,
          status: "success",
        }),
      );
    } catch (error) {
      setState((prev) =>
        OAuthStateSchema.parse({
          ...prev,
          status: "error",
          errorMessage: error instanceof Error ? error.message : "Failed to complete OAuth",
        }),
      );
      throw error;
    }
  }, [state.deviceAuthId, state.flowId, state.userCode]);

  const manualCallback = useCallback(async (callbackUrl: string) => {
    try {
      const response = await submitManualOauthCallback({
        callbackUrl,
        ...(state.flowId ? { flowId: state.flowId } : {}),
      });
      setState((prev) =>
        OAuthStateSchema.parse({
          ...prev,
            status: response.status === "success" ? "success" : response.status === "pending" ? "pending" : "error",
          errorMessage: response.errorMessage,
          probeStatusCode: response.probeStatusCode,
        }),
      );
      return response;
    } catch (error) {
      setState((prev) =>
        OAuthStateSchema.parse({
          ...prev,
          status: "error",
          errorMessage: error instanceof Error ? error.message : "Failed to process OAuth callback",
        }),
      );
      throw error;
    }
  }, [state.flowId]);

  useEffect(() => {
    if (state.status !== "pending" || !state.intervalSeconds || state.intervalSeconds <= 0) {
      clearPollTimer();
      return;
    }
    clearPollTimer();
    pollTimerRef.current = window.setInterval(() => {
      void poll();
    }, state.intervalSeconds * 1000);
    return clearPollTimer;
  }, [clearPollTimer, poll, state.intervalSeconds, state.status]);

  useEffect(() => {
    if (state.status !== "pending" || !state.expiresInSeconds || state.expiresInSeconds <= 0) {
      clearCountdownTimer();
      return;
    }
    clearCountdownTimer();
    countdownTimerRef.current = window.setInterval(() => {
      setState((prev) =>
        OAuthStateSchema.parse({
          ...prev,
          expiresInSeconds: Math.max(0, (prev.expiresInSeconds ?? 0) - 1),
        }),
      );
    }, 1000);
    return clearCountdownTimer;
  }, [clearCountdownTimer, state.expiresInSeconds, state.status]);

  useEffect(() => {
    if (state.status === "success" || state.status === "error") {
      clearPollTimer();
      clearCountdownTimer();
    }
  }, [clearCountdownTimer, clearPollTimer, state.status]);

  return {
    state,
    start,
    poll,
    complete,
    manualCallback,
    reset,
  };
}
