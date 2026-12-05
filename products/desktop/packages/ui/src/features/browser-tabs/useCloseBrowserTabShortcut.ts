import {
  GLOBAL_HOTKEY_OPTIONS,
  SHORTCUTS,
} from "@posthog/ui/features/command/keyboard-shortcuts";
import { useHotkeys } from "react-hotkeys-hook";

export function useCloseBrowserTabShortcut(
  activeTabId: string | null,
  onClose: (tabId: string) => void,
): void {
  useHotkeys(
    SHORTCUTS.CLOSE_TAB,
    () => {
      if (activeTabId) onClose(activeTabId);
    },
    GLOBAL_HOTKEY_OPTIONS,
  );
}
