import { DragDropProvider } from "@dnd-kit/react";
import type { BrowserTab } from "@posthog/shared";
import { TabTile } from "@posthog/ui/features/tab-tiling/TabTile";
import { isMac } from "@posthog/ui/utils/platform";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { HotkeysProvider } from "react-hotkeys-hook";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { usePanelLayoutStore } from "../panelLayoutStore";
import { assertActiveTab, getLayout, getPanelTree } from "../panelTestHelpers";
import { usePanelKeyboardShortcuts } from "./usePanelKeyboardShortcuts";

vi.mock("@posthog/ui/shell/analytics", () => ({ track: vi.fn() }));

vi.mock("@posthog/ui/features/tasks/useTasks", () => ({
  useTasks: () => ({ data: [] }),
}));
vi.mock("@posthog/ui/features/canvas/stores/activityDetailStore", () => ({
  useActivitySelection: () => null,
}));
vi.mock(
  "@posthog/ui/features/task-detail/components/TaskHeaderActions",
  () => ({ TaskHeaderActions: () => null }),
);
vi.mock("@posthog/ui/features/tab-tiling/TileTabContent", () => ({
  TileTabContent: function TaskPanel({ tab }: { tab: BrowserTab }) {
    usePanelKeyboardShortcuts(tab.id);
    return <textarea aria-label={tab.id} />;
  },
}));

function SplitTasks() {
  const [focused, setFocused] = useState("left");
  return (
    <HotkeysProvider initiallyActiveScopes={["taskDetail"]}>
      <DragDropProvider>
        {["left", "right"].map((id, position) => (
          <TabTile
            key={id}
            tab={{
              id,
              windowId: "window",
              href: null,
              viewState: null,
              taskId: id,
              dashboardId: null,
              channelId: null,
              channelSection: null,
              appView: null,
              position,
              createdAt: 0,
              lastActiveAt: 0,
            }}
            isActive={focused === id}
            onActivate={(tab) => setFocused(tab.id)}
            onUntile={vi.fn()}
            dropTarget={false}
            groupFull={false}
          />
        ))}
      </DragDropProvider>
    </HotkeysProvider>
  );
}

describe("panel shortcuts in tiled tasks", () => {
  beforeEach(() => {
    const state = usePanelLayoutStore.getState();
    state.clearAllLayouts();
    for (const taskId of ["left", "right"]) {
      state.initializeTask(taskId);
      state.openFile(taskId, `${taskId}.ts`);
    }
  });

  it("keeps the selected tile when a mounting editor takes DOM focus", () => {
    render(<SplitTasks />);
    const left = screen.getByRole("textbox", { name: "left" });
    const right = screen.getByRole("textbox", { name: "right" });

    // The terminal focuses its textarea when it attaches, even in a background tile.
    left.focus();
    right.focus();
    fireEvent.keyDown(right, { key: "w", code: "KeyW", metaKey: true });
    expect(getLayout("left").openFiles).toEqual([]);
    expect(getLayout("right").openFiles).toEqual(["right.ts"]);
  });

  it("closes only the file in the tile whose editor was clicked", async () => {
    render(<SplitTasks />);
    await userEvent.click(screen.getByRole("textbox", { name: "right" }));

    fireEvent.keyDown(screen.getByRole("textbox", { name: "right" }), {
      key: "w",
      code: "KeyW",
      metaKey: true,
    });

    expect(getLayout("right").openFiles).toEqual([]);
    expect(getLayout("left").openFiles).toEqual(["left.ts"]);
  });

  it.each([false, true])(
    "closes the file in the tile entered by Tab (shift: %s)",
    async (shift) => {
      render(<SplitTasks />);
      const rightEditor = screen.getByRole("textbox", { name: "right" });
      const headerButton = screen.getAllByRole("button", {
        name: "Remove from split",
      })[1];
      const nextControl = document.createElement("button");
      document.body.append(nextControl);
      (shift ? nextControl : headerButton).focus();
      await userEvent.tab({ shift });
      nextControl.remove();
      expect(rightEditor).toHaveFocus();

      fireEvent.keyDown(rightEditor, { key: "w", code: "KeyW", metaKey: true });
      expect(getLayout("right").openFiles).toEqual([]);
      expect(getLayout("left").openFiles).toEqual(["left.ts"]);
    },
  );

  it("switches inner tabs only in the currently focused task", async () => {
    render(<SplitTasks />);
    await userEvent.click(screen.getByRole("textbox", { name: "right" }));
    const switchToFirst = {
      key: "1",
      code: "Digit1",
      ctrlKey: isMac,
      altKey: !isMac,
    };

    fireEvent.keyDown(
      screen.getByRole("textbox", { name: "right" }),
      switchToFirst,
    );
    assertActiveTab(getPanelTree("right"), "main-panel", "logs");
    assertActiveTab(getPanelTree("left"), "main-panel", "file-left.ts");

    await userEvent.click(screen.getByRole("textbox", { name: "left" }));
    fireEvent.keyDown(screen.getByRole("textbox", { name: "left" }), {
      ...switchToFirst,
      key: "2",
      code: "Digit2",
    });
    assertActiveTab(getPanelTree("left"), "main-panel", "shell");
    assertActiveTab(getPanelTree("right"), "main-panel", "logs");
  });
});
