import { useState } from "react";
import { Bot } from "lucide-react";

import { AlertMessage } from "@/components/alert-message";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useClaudeProxySettings } from "@/features/settings/hooks/use-settings";
import { getErrorMessageOrNull } from "@/utils/errors";

export type ClaudeProxySettingsProps = {
  disabled?: boolean;
};

/**
 * Target of API keys with "Claude Proxy" enabled: an Anthropic Messages-format
 * Claude Code proxy. Requests from those keys always run on Claude Opus 5.5
 * at medium effort. The API key is write-only; leave it blank to keep it.
 */
export function ClaudeProxySettings({ disabled = false }: ClaudeProxySettingsProps) {
  const { claudeProxyQuery, updateMutation } = useClaudeProxySettings();
  const [url, setUrl] = useState<string | null>(null);
  const [apiKey, setApiKey] = useState("");

  const current = claudeProxyQuery.data;
  const urlValue = url ?? current?.url ?? "";
  const busy = disabled || updateMutation.isPending;
  const error = getErrorMessageOrNull(claudeProxyQuery.error) || getErrorMessageOrNull(updateMutation.error);
  const urlChanged = url !== null && url.trim() !== (current?.url ?? "");
  const canSave = !busy && (urlChanged || apiKey.trim().length > 0);

  const handleSave = async () => {
    if (!canSave) {
      return;
    }
    await updateMutation.mutateAsync({
      ...(urlChanged ? { url: urlValue.trim() } : {}),
      ...(apiKey.trim() ? { apiKey: apiKey.trim() } : {}),
    });
    setUrl(null);
    setApiKey("");
  };

  const handleClearKey = async () => {
    await updateMutation.mutateAsync({ apiKey: "" });
    setApiKey("");
  };

  return (
    <section id="claude-proxy" className="scroll-mt-16 space-y-3 rounded-xl border bg-card p-5">
      <div className="flex items-center gap-2.5">
        <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-primary/10">
          <Bot className="h-4 w-4 text-primary" aria-hidden="true" />
        </div>
        <div>
          <h3 className="text-sm font-semibold">Claude Proxy</h3>
          <p className="text-xs text-muted-foreground">
            API keys with "Claude Proxy" enabled send Codex requests to this Anthropic-format proxy as Claude Opus
            5.5 (medium effort).
          </p>
        </div>
      </div>

      {error ? <AlertMessage variant="error">{error}</AlertMessage> : null}

      <div className="space-y-2">
        <label htmlFor="claude-proxy-url" className="text-xs font-medium">
          Proxy URL
        </label>
        <Input
          id="claude-proxy-url"
          value={urlValue}
          onChange={(event) => setUrl(event.target.value)}
          placeholder="https://claude-proxy.example.com"
          className="h-8 font-mono text-xs"
          autoComplete="off"
          disabled={busy}
        />
      </div>

      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <label htmlFor="claude-proxy-api-key" className="text-xs font-medium">
            API key
          </label>
          {current?.apiKeyConfigured ? (
            <Badge variant="secondary" className="text-[10px]">
              Configured
            </Badge>
          ) : (
            <Badge variant="outline" className="text-[10px]">
              Not set
            </Badge>
          )}
        </div>
        <Input
          id="claude-proxy-api-key"
          type="password"
          value={apiKey}
          onChange={(event) => setApiKey(event.target.value)}
          placeholder={current?.apiKeyConfigured ? "Leave blank to keep the current key" : "sk-ant-..."}
          className="h-8 font-mono text-xs"
          autoComplete="new-password"
          disabled={busy}
        />
      </div>

      <div className="flex gap-2">
        <Button type="button" size="sm" className="h-8 text-xs" onClick={() => void handleSave()} disabled={!canSave}>
          Save
        </Button>
        {current?.apiKeyConfigured ? (
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-8 text-xs"
            onClick={() => void handleClearKey()}
            disabled={busy}
          >
            Remove key
          </Button>
        ) : null}
      </div>
    </section>
  );
}
