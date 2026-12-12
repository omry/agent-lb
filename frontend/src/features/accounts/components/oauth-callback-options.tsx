import { useQuery } from "@tanstack/react-query";
import { useId } from "react";

import { Input } from "@/components/ui/input";
import { getOauthConfig } from "@/features/accounts/api";

type OauthCallbackOptionsProps = {
  provider: "openai" | "gemini";
  value: string | undefined;
  onChange: (value: string) => void;
};

export function OauthCallbackOptions({ provider, value, onChange }: OauthCallbackOptionsProps) {
  const id = useId();
  const config = useQuery({ queryKey: ["oauth", "config", provider], queryFn: () => getOauthConfig(provider) });

  return (
    <details className="rounded-lg border p-3 text-xs">
      <summary className="cursor-pointer font-medium">Advanced</summary>
      <div className="mt-3 space-y-2">
        <label htmlFor={id} className="font-medium">Callback URL (optional)</label>
        <Input
          id={id}
          type="url"
          value={value ?? config.data?.callbackUrl ?? ""}
          onChange={(event) => onChange(event.target.value)}
          maxLength={2048}
          placeholder={config.isPending ? "Loading default…" : "Use server default"}
          aria-describedby={`${id}-help`}
        />
        <p id={`${id}-help`} className="text-muted-foreground">
          Prefilled with the server default. Change it only if you need a different callback URL.{" "}
          {provider === "gemini" ? (
            <>
              Google must accept the complete callback URL for the selected client. Automatic completion requires
              it to reach the proxy’s configured listener at /callback or /auth/callback. If the browser cannot
              return to this proxy, paste the returned URL or code into the sign-in pane.
            </>
          ) : (
            <>
              A custom URL must be accepted by OpenAI. Automatic completion requires it to reach the proxy’s callback
              listener.
            </>
          )}
        </p>
        {config.isError ? (
          <p role="alert" className="text-destructive">Could not load the callback URL. Continuing without an override uses the server default.</p>
        ) : null}
      </div>
    </details>
  );
}

export function OauthCallbackDestination({ url }: { url: string | null }) {
  if (!url) return null;
  return (
    <div className="space-y-1.5">
      <p className="text-xs font-medium text-muted-foreground">Callback URL</p>
      <p className="break-all rounded-lg border bg-muted/20 px-3 py-2 font-mono text-xs">{url}</p>
      <p className="text-xs text-muted-foreground">
        After sign-in, paste the returned URL or code below if the browser does not return to this proxy.
      </p>
    </div>
  );
}
