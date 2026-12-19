import {
  normalizeBranchPrefix,
  validateBranchPrefix,
} from "@posthog/core/git-interaction/branchName";
import { ANALYTICS_EVENTS } from "@posthog/shared";
import { useSettingsStore } from "@posthog/ui/features/settings/settingsStore";
import { track } from "@posthog/ui/shell/analytics";
import { TextField } from "@radix-ui/themes";
import { useEffect, useState } from "react";

/**
 * The prefix suggested branch names start with. Typing edits a local draft;
 * blur or Enter normalizes and checks it once, so the store only ever holds ""
 * or a prefix git accepts, and a refused one stays in the field with the reason.
 */
export function BranchPrefixField() {
  const branchPrefix = useSettingsStore((s) => s.branchPrefix);
  const setBranchPrefix = useSettingsStore((s) => s.setBranchPrefix);
  const [draft, setDraft] = useState(branchPrefix);
  const [error, setError] = useState<string | null>(null);

  // Follow the stored value when it changes underneath the field, as it does
  // when persisted settings hydrate after the first render.
  useEffect(() => {
    setDraft(branchPrefix);
  }, [branchPrefix]);

  const commit = () => {
    const next = normalizeBranchPrefix(draft);
    const problem = validateBranchPrefix(next);
    if (problem) {
      setError(problem);
      return;
    }
    setError(null);
    setDraft(next);
    if (next === branchPrefix) return;
    track(ANALYTICS_EVENTS.SETTING_CHANGED, {
      setting_name: "branch_prefix",
      new_value: next,
      old_value: branchPrefix,
    });
    setBranchPrefix(next);
  };

  return (
    <div className="flex flex-col items-end gap-1">
      <TextField.Root
        size="1"
        aria-label="Branch prefix"
        aria-invalid={error !== null}
        placeholder="No prefix"
        value={draft}
        onChange={(e) => {
          setDraft(e.target.value);
          setError(null);
        }}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === "Enter") commit();
        }}
        spellCheck={false}
        className="w-[200px]"
      />
      {error && (
        <span role="alert" className="text-(--red-11) text-xs">
          {error}
        </span>
      )}
    </div>
  );
}
