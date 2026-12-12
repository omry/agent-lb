import { useCallback, useState } from "react";

import { Button } from "@/components/ui/button";

type ManualCallbackInputProps = {
  onSubmit: (callbackUrl: string) => Promise<void>;
  disabled?: boolean;
};

export function ManualCallbackInput(props: ManualCallbackInputProps) {
  return (
    <ManualCallbackInputBody
      key={props.disabled ? "disabled" : "enabled"}
      {...props}
    />
  );
}

function ManualCallbackInputBody({
  onSubmit,
  disabled = false,
}: ManualCallbackInputProps) {
  const [callbackUrl, setCallbackUrl] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = useCallback(async () => {
    if (!callbackUrl.trim()) return;
    setSubmitting(true);
    try {
      await onSubmit(callbackUrl.trim());
      setCallbackUrl("");
    } catch {
      return;
    } finally {
      setSubmitting(false);
    }
  }, [callbackUrl, onSubmit]);

  return (
    <div className="space-y-1.5">
      <p className="text-xs font-medium text-muted-foreground">
        Paste callback URL or code
      </p>
      <div className="flex items-center gap-2">
        <input
          type="text"
          value={callbackUrl}
          onChange={(e) => setCallbackUrl(e.target.value)}
          disabled={disabled}
          placeholder="code...#state... or callback URL"
          className="flex-1 rounded-lg border bg-muted/20 px-3 py-2 font-mono text-xs outline-none focus:ring-1 focus:ring-primary disabled:cursor-not-allowed disabled:opacity-60"
        />
        <Button
          type="button"
          size="sm"
          className="h-8 cursor-pointer px-3 text-xs disabled:cursor-not-allowed"
          disabled={disabled || !callbackUrl.trim() || submitting}
          onClick={() => void handleSubmit()}
        >
          {submitting ? "Submitting..." : "Submit"}
        </Button>
      </div>
    </div>
  );
}

