import { useQuery } from "@tanstack/react-query";
import { useId } from "react";

import { Input } from "@/components/ui/input";
import { getOauthConfig } from "@/features/accounts/api";

type OauthCallbackOptionsProps = {
  value: string | undefined;
  onChange: (value: string) => void;
};

export function OauthCallbackOptions({ value, onChange }: OauthCallbackOptionsProps) {
  const id = useId();
  const config = useQuery({ queryKey: ["oauth", "config"], queryFn: getOauthConfig });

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
          Prefilled with the server default. Change it only if you need a different callback URL.
          A custom URL must be accepted by OpenAI and reach the proxy’s callback listener.
        </p>
        {config.isError ? (
          <p role="alert" className="text-destructive">Could not load the callback URL. Continuing without an override uses the server default.</p>
        ) : null}
      </div>
    </details>
  );
}
