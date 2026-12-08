import { usePanelKeyboardShortcuts } from "@posthog/ui/features/panels/hooks/usePanelKeyboardShortcuts";
import { usePanelLayoutStore } from "@posthog/ui/features/panels/panelLayoutStore";
import {
  assertActiveTab,
  getPanelTree,
} from "@posthog/ui/features/panels/panelTestHelpers";
import { TileProvider } from "@posthog/ui/features/tab-tiling/tileContext";
import { fireEvent, render } from "@testing-library/react";
import { HotkeysProvider } from "react-hotkeys-hook";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useCloseBrowserTabShortcut } from "./useCloseBrowserTabShortcut";

vi.mock("@posthog/ui/shell/analytics", () => ({ track: vi.fn() }));

function Panel() {
  usePanelKeyboardShortcuts("task");
  return <textarea aria-label="Terminal" />;
}

function Strip({
  tabId,
  onClose,
}: {
  tabId: string;
  onClose: (id: string) => void;
}) {
  useCloseBrowserTabShortcut(tabId, onClose);
  return null;
}

function pressClose(target: HTMLElement, modifiers: KeyboardEventInit) {
  const keys = { key: "w", code: "KeyW", ...modifiers };
  expect(fireEvent.keyDown(target, keys)).toBe(false);
  fireEvent.keyUp(target, keys);
}

describe("browser tab close shortcut", () => {
  beforeEach(() => {
    const store = usePanelLayoutStore.getState();
    store.clearAllLayouts();
    store.initializeTask("task");
    store.setActiveTab("task", "main-panel", "shell");
  });

  it.each(["strip first", "panel first"])(
    "closes the focused tile's terminal before its browser tab (%s)",
    (order) => {
      const onClose = vi.fn();
      const strip = <Strip tabId="task-tab" onClose={onClose} />;
      const panel = (
        <TileProvider value={{ focused: true }}>
          <Panel />
        </TileProvider>
      );
      const view = render(
        <HotkeysProvider initiallyActiveScopes={["taskDetail"]}>
          {order === "strip first" ? strip : panel}
          {order === "strip first" ? panel : strip}
        </HotkeysProvider>,
      );
      const terminal = view.getByRole("textbox");

      pressClose(terminal, { metaKey: true });
      assertActiveTab(getPanelTree("task"), "main-panel", "logs");
      expect(onClose).not.toHaveBeenCalled();

      pressClose(terminal, { metaKey: true });
      expect(onClose.mock.calls).toEqual([["task-tab"]]);
    },
  );

  it("closes the browser tab when the task panel loses focus or unmounts", () => {
    const onClose = vi.fn();
    const renderTiles = (focused: boolean, mounted: boolean, tabId: string) => (
      <HotkeysProvider initiallyActiveScopes={["taskDetail"]}>
        <Strip tabId={tabId} onClose={onClose} />
        {mounted && (
          <TileProvider value={{ focused }}>
            <Panel />
          </TileProvider>
        )}
      </HotkeysProvider>
    );
    const view = render(renderTiles(true, true, "task-tab"));
    view.rerender(renderTiles(false, true, "inbox-tab"));

    pressClose(document.body, { ctrlKey: true });
    expect(onClose.mock.calls).toEqual([["inbox-tab"]]);

    // Loading and error screens can retain a task's persisted panel layout.
    view.rerender(renderTiles(false, false, "task-tab"));
    pressClose(document.body, { ctrlKey: true });
    expect(onClose.mock.calls).toEqual([["inbox-tab"], ["task-tab"]]);
    assertActiveTab(getPanelTree("task"), "main-panel", "shell");
  });

  it("lets a control handle the key before either close shortcut", () => {
    const onClose = vi.fn();
    const view = render(
      <HotkeysProvider initiallyActiveScopes={["taskDetail"]}>
        <Strip tabId="task-tab" onClose={onClose} />
        <Panel />
      </HotkeysProvider>,
    );
    const target = view.getByRole("textbox");
    target.addEventListener("keydown", (event) => event.stopPropagation());

    fireEvent.keyDown(target, { key: "w", code: "KeyW", metaKey: true });
    fireEvent.keyUp(target, { key: "w", code: "KeyW", metaKey: true });

    assertActiveTab(getPanelTree("task"), "main-panel", "shell");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("closes an editor embedded in an unsplit feed before the feed tab", () => {
    const onClose = vi.fn();
    const view = render(
      <HotkeysProvider initiallyActiveScopes={["taskDetail"]}>
        <Strip tabId="feed" onClose={onClose} />
        <Panel />
      </HotkeysProvider>,
    );

    pressClose(view.getByRole("textbox"), { ctrlKey: true });
    assertActiveTab(getPanelTree("task"), "main-panel", "logs");
    expect(onClose).not.toHaveBeenCalled();

    pressClose(document.body, { ctrlKey: true });
    expect(onClose.mock.calls).toEqual([["feed"]]);
  });
});
