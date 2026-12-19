import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const getWorktreeLocation = vi.hoisted(() => vi.fn());
const setWorktreeLocation = vi.hoisted(() => vi.fn());
const track = vi.hoisted(() => vi.fn());

vi.mock("@posthog/ui/shell/analytics", () => ({ track }));

vi.mock("@posthog/host-router/react", () => ({
  useHostTRPCClient: () => ({
    os: {
      getWorktreeLocation: { query: getWorktreeLocation },
      setWorktreeLocation: { mutate: setWorktreeLocation },
      selectDirectory: { query: vi.fn() },
    },
    additionalDirectories: {
      listDefaults: { query: vi.fn().mockResolvedValue([]) },
      addDefault: { mutate: vi.fn() },
      removeDefault: { mutate: vi.fn() },
    },
  }),
}));

vi.mock("../../folder-picker/FolderPicker", () => ({
  FolderPicker: ({
    onChange,
    placeholder,
    value,
  }: {
    onChange: (path: string) => void;
    placeholder: string;
    value: string;
  }) => (
    <button
      type="button"
      onClick={() => onChange("/tmp/posthog-desktop/worktrees")}
    >
      {value || placeholder}
    </button>
  ),
}));

import { ANALYTICS_EVENTS } from "@posthog/shared";
import { useSettingsStore } from "../settingsStore";
import { WorkspacesSettings } from "./WorkspacesSettings";

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

describe("WorkspacesSettings", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getWorktreeLocation.mockResolvedValue("/tmp/existing-worktrees");
    setWorktreeLocation.mockResolvedValue(undefined);
    useSettingsStore.setState({ branchPrefix: "posthog/" });
  });

  it("loads and saves the runtime worktree location", async () => {
    const user = userEvent.setup();
    render(<WorkspacesSettings />, { wrapper });

    const picker = await screen.findByText("/tmp/existing-worktrees");
    await user.click(picker);

    await waitFor(() =>
      expect(setWorktreeLocation).toHaveBeenCalledWith({
        location: "/tmp/posthog-desktop/worktrees",
      }),
    );
  });

  it("saves a normalized branch prefix when the field loses focus", async () => {
    const user = userEvent.setup();
    render(<WorkspacesSettings />, { wrapper });

    const field = screen.getByRole<HTMLInputElement>("textbox", {
      name: "Branch prefix",
    });
    expect(field.value).toBe("posthog/");
    await user.clear(field);
    await user.type(field, " team/raj ");
    expect(useSettingsStore.getState().branchPrefix).toBe("posthog/");
    await user.tab();

    expect(useSettingsStore.getState().branchPrefix).toBe("team/raj/");
    expect(field.value).toBe("team/raj/");
    expect(track).toHaveBeenCalledTimes(1);
    expect(track).toHaveBeenCalledWith(ANALYTICS_EVENTS.SETTING_CHANGED, {
      setting_name: "branch_prefix",
      new_value: "team/raj/",
      old_value: "posthog/",
    });
  });

  it("keeps the saved prefix and says why git would refuse a new one", async () => {
    const user = userEvent.setup();
    render(<WorkspacesSettings />, { wrapper });

    const field = screen.getByRole<HTMLInputElement>("textbox", {
      name: "Branch prefix",
    });
    await user.clear(field);
    await user.type(field, "feat:{Enter}");

    expect(screen.getByRole("alert").textContent).toContain(":");
    expect(field.value).toBe("feat:");
    expect(useSettingsStore.getState().branchPrefix).toBe("posthog/");
    expect(track).not.toHaveBeenCalled();
  });

  it("saves an empty field as no prefix", async () => {
    const user = userEvent.setup();
    render(<WorkspacesSettings />, { wrapper });

    await user.clear(screen.getByRole("textbox", { name: "Branch prefix" }));
    await user.tab();

    expect(useSettingsStore.getState().branchPrefix).toBe("");
  });
});
