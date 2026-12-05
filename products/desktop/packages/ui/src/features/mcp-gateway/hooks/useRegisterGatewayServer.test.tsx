import type { GatewayInstallRequest } from "@posthog/core/mcp-gateway/gatewayAddServer";
import {
  gatewayKeys,
  YOU_SCOPE,
} from "@posthog/ui/features/mcp-gateway/hooks/gatewayKeys";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  installCustom: vi.fn(),
  getServers: vi.fn(),
  getInstallations: vi.fn(),
  refreshTools: vi.fn(),
  getCallbackUrl: vi.fn(),
  openAndWait: vi.fn(),
  toastWarning: vi.fn(),
}));

vi.mock("@posthog/ui/features/auth/authClient", () => ({
  useOptionalAuthenticatedClient: () => ({
    installCustomMcpServer: mocks.installCustom,
    getMcpGatewayServers: mocks.getServers,
    getMcpServerInstallations: mocks.getInstallations,
    refreshMcpInstallationTools: mocks.refreshTools,
  }),
}));

vi.mock("@posthog/host-router/react", () => ({
  useHostTRPCClient: () => ({
    mcpCallback: {
      getCallbackUrl: { query: mocks.getCallbackUrl },
      openAndWaitForCallback: { mutate: mocks.openAndWait },
    },
  }),
}));

vi.mock("@posthog/ui/primitives/toast", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: mocks.toastWarning },
}));

import { useRegisterGatewayServer } from "./useRegisterGatewayServer";

const request: GatewayInstallRequest = {
  name: "Linear",
  url: "https://mcp.linear.app/sse",
  description: "",
  auth_type: "oauth",
};

function gatewayServer(overrides: Record<string, unknown> = {}) {
  return {
    id: "srv-1",
    name: "Linear",
    url: "https://mcp.linear.app/sse",
    description: "",
    category: "dev",
    is_team_enabled: true,
    icon_key: "",
    docs_url: "",
    template_id: null,
    template_auth_type: null,
    auth_type: null,
    tool_count: 0,
    connections: [],
    your_connection: {
      installation_id: "inst-1",
      is_enabled: true,
      pending_oauth: false,
      needs_reauth: false,
      last_used_at: null,
    },
    agents: [],
    revoked_user_ids: [],
    is_revoked_for_you: false,
    created_by: null,
    created_at: "2026-07-30T00:00:00Z",
    updated_at: "2026-07-30T00:00:00Z",
    ...overrides,
  };
}

let queryClient: QueryClient;

function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

describe("useRegisterGatewayServer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    mocks.getCallbackUrl.mockResolvedValue({ callbackUrl: "posthog://cb" });
    mocks.openAndWait.mockResolvedValue({ success: true });
    mocks.installCustom.mockResolvedValue({ redirect_url: "https://oauth" });
    mocks.refreshTools.mockResolvedValue([]);
    mocks.getInstallations.mockResolvedValue([
      {
        id: "inst-1",
        url: request.url,
        is_owner: true,
        gateway_server_id: "srv-1",
      },
    ]);
  });

  async function register(url = request.url) {
    const { result } = renderHook(() => useRegisterGatewayServer(), {
      wrapper,
    });
    let outcome: { created: unknown; discoveredTools: boolean } | null = null;
    act(() => {
      result.current.register(
        { request: { ...request, url } },
        {
          onSuccess: (data) => {
            outcome = data;
          },
        },
      );
    });
    await waitFor(() => expect(outcome).not.toBeNull());
    return outcome as unknown as {
      created: { id: string } | null;
      discoveredTools: boolean;
    };
  }

  it("lists the new server's tools so the detail page isn't empty", async () => {
    mocks.getServers.mockResolvedValue([gatewayServer()]);
    const toolsKey = gatewayKeys.tools("srv-1", YOU_SCOPE);
    queryClient.setQueryData(toolsKey, []);

    const outcome = await register();

    expect(mocks.refreshTools).toHaveBeenCalledWith("inst-1");
    expect(outcome.discoveredTools).toBe(true);
    // The detail page's catalog query must re-read what the listing stored.
    expect(queryClient.getQueryState(toolsKey)?.isInvalidated).toBe(true);
  });

  // Teammates' registrations list only their origin, so equal URLs can't tell them apart.
  it.each(["https://mcp.linear.app/sse", "https://mcp.linear.app"])(
    "finds the new server among teammates' registrations on one origin when adding %s",
    async (url) => {
      mocks.getServers.mockResolvedValue([
        gatewayServer({ id: "srv-other", url: "https://mcp.linear.app" }),
        gatewayServer({ url: "https://mcp.linear.app" }),
      ]);
      mocks.getInstallations.mockResolvedValue([
        { id: "inst-other", url: "https://mcp.linear.app", is_owner: false },
        { id: "inst-1", url, is_owner: true, gateway_server_id: "srv-1" },
      ]);

      const outcome = await register(url);

      expect(outcome.created?.id).toBe("srv-1");
    },
  );

  it("still registers the server when the tool listing fails, and says so", async () => {
    mocks.getServers.mockResolvedValue([gatewayServer()]);
    mocks.refreshTools.mockRejectedValue(new Error("upstream down"));

    const outcome = await register();

    expect(outcome.created?.id).toBe("srv-1");
    expect(outcome.discoveredTools).toBe(false);
    // The upstream reason can carry a fragment of the server's response body,
    // so the toast stays a fixed recovery message.
    expect(mocks.toastWarning).toHaveBeenCalledWith(
      "Added, but listing the server's tools failed. Open the server to try again.",
    );
  });

  it("reports a server that vanished from the registry before the listing", async () => {
    mocks.getServers.mockResolvedValue([]);

    const outcome = await register();

    expect(mocks.refreshTools).not.toHaveBeenCalled();
    expect(outcome.created).toBeNull();
    expect(mocks.toastWarning).toHaveBeenCalledWith(
      "Added, but listing the server's tools failed. Open the server to try again.",
    );
  });

  it("skips the listing when the credential is still mid-OAuth", async () => {
    mocks.getServers.mockResolvedValue([
      gatewayServer({
        your_connection: {
          installation_id: "inst-1",
          is_enabled: true,
          pending_oauth: true,
          needs_reauth: false,
          last_used_at: null,
        },
      }),
    ]);

    const outcome = await register();

    expect(mocks.refreshTools).not.toHaveBeenCalled();
    expect(outcome.created?.id).toBe("srv-1");
  });
});
