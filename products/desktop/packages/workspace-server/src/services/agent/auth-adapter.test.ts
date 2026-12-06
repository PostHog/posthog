import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mockFetch = vi.hoisted(() => vi.fn());

vi.stubGlobal("fetch", mockFetch);

import { configureCustomCloud } from "@posthog/shared";
import { Container } from "inversify";
import { NO_PROJECT_GATEWAY_ERROR } from "../auth-proxy/gateway-proxy";
import { AUTH_PROXY_SERVICE } from "../auth-proxy/identifiers";
import { MCP_PROXY_SERVICE } from "../mcp-proxy/identifiers";
import { AgentAuthAdapter } from "./auth-adapter";
import { AGENT_AUTH, AGENT_LOGGER } from "./identifiers";

const baseCredentials = {
  apiHost: "https://app.posthog.com",
  projectId: 1,
};

function createDependencies() {
  return {
    authService: {
      getValidAccessToken: vi.fn().mockResolvedValue({
        accessToken: "test-access-token",
        apiHost: "https://app.posthog.com",
      }),
      refreshAccessToken: vi.fn().mockResolvedValue({
        accessToken: "fresh-access-token",
        apiHost: "https://app.posthog.com",
      }),
      getState: vi.fn(
        (): {
          currentProjectId: number | null;
          sessionType?: "persistent" | "impersonated" | null;
        } => ({
          currentProjectId: 1,
          sessionType: "persistent",
        }),
      ),
      authenticatedFetch: vi
        .fn()
        .mockImplementation(
          async (
            fetchImpl: typeof fetch,
            input: string | Request,
            init?: RequestInit,
          ) => fetchImpl(input, init),
        ),
    },
    authProxy: {
      start: vi.fn().mockResolvedValue("http://127.0.0.1:9999"),
    },
    mcpProxy: {
      start: vi.fn().mockResolvedValue(undefined),
      register: vi
        .fn()
        .mockImplementation(
          (id: string) => `http://127.0.0.1:9998/${encodeURIComponent(id)}`,
        ),
    },
    loggerFactory: {
      scope: () => ({
        info: vi.fn(),
        error: vi.fn(),
        warn: vi.fn(),
        debug: vi.fn(),
      }),
    },
  };
}

describe("AgentAuthAdapter", () => {
  let adapter: AgentAuthAdapter;
  let deps: ReturnType<typeof createDependencies>;

  beforeEach(() => {
    vi.clearAllMocks();
    mockFetch.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ results: [] }),
    });

    deps = createDependencies();
    adapter = new AgentAuthAdapter(
      deps.authService as never,
      deps.authProxy as never,
      deps.mcpProxy as never,
      deps.loggerFactory as never,
      {
        getRoute: vi.fn().mockResolvedValue({
          mode: "blocked",
          reason: "x",
          detail: "x",
          status: 503,
        }),
        remint: vi.fn(),
        fallBack: vi.fn(),
      } as never,
    );
  });

  it("refuses to resolve without a gateway credential source", () => {
    const container = new Container();
    container.bind(AGENT_AUTH).toConstantValue(deps.authService);
    container.bind(AUTH_PROXY_SERVICE).toConstantValue(deps.authProxy);
    container.bind(MCP_PROXY_SERVICE).toConstantValue(deps.mcpProxy);
    container.bind(AGENT_LOGGER).toConstantValue(deps.loggerFactory);
    container.bind(AgentAuthAdapter).toSelf();

    expect(() => container.get(AgentAuthAdapter)).toThrow();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe("ensureGatewayProxy", () => {
    function withSource(getRoute: ReturnType<typeof vi.fn>) {
      const authProxy = {
        start: vi.fn().mockResolvedValue("http://127.0.0.1:9999/forward"),
        startGatewaySession: vi
          .fn()
          .mockResolvedValue("http://127.0.0.1:9999/session"),
      };
      const source = { getRoute, remint: vi.fn(), fallBack: vi.fn() };
      const withGo = new AgentAuthAdapter(
        deps.authService as never,
        authProxy as never,
        deps.mcpProxy as never,
        deps.loggerFactory as never,
        source as never,
      );
      return { withGo, authProxy };
    }

    it("gives a blocked org a session target that answers the usage limit", async () => {
      const { withGo, authProxy } = withSource(
        vi.fn().mockResolvedValue({
          mode: "blocked",
          reason: "credit_bucket_exhausted",
          detail: "limit",
        }),
      );

      const result = await withGo.ensureGatewayProxy(1);

      expect(result.proxyUrl).toBe("http://127.0.0.1:9999/session");
      expect(authProxy.startGatewaySession).toHaveBeenCalled();
      expect(authProxy.start).not.toHaveBeenCalled();
    });

    it("uses a Go session target when the project has a session token", async () => {
      const getRoute = vi
        .fn()
        .mockResolvedValue({ mode: "go", token: "phe_x" });
      const { withGo, authProxy } = withSource(getRoute);

      const result = await withGo.ensureGatewayProxy(1);

      expect(getRoute).toHaveBeenCalledWith(1, { awaitRecheck: true });
      expect(result).toEqual({ proxyUrl: "http://127.0.0.1:9999/session" });
      expect(authProxy.startGatewaySession).toHaveBeenCalledWith({
        projectId: 1,
        headers: undefined,
      });
    });

    it("lets a caller skip waiting on a due re-check", async () => {
      const getRoute = vi
        .fn()
        .mockResolvedValue({ mode: "go", token: "phe_x" });
      const { withGo } = withSource(getRoute);

      await withGo.ensureGatewayProxy(1, {
        awaitRecheck: false,
      });

      expect(getRoute).toHaveBeenCalledWith(1, { awaitRecheck: false });
    });

    it.each([
      [
        "a refused route",
        vi.fn().mockResolvedValue({
          mode: "blocked",
          reason: "not_rolled_out",
          detail: "unavailable",
          status: 403,
        }),
      ],
      ["a failing source", vi.fn().mockRejectedValue(new Error("boom"))],
    ])("keeps a session target on %s", async (_label, getRoute) => {
      const { withGo, authProxy } = withSource(getRoute);

      const result = await withGo.ensureGatewayProxy(1);

      expect(result).toEqual({ proxyUrl: "http://127.0.0.1:9999/session" });
      expect(authProxy.start).not.toHaveBeenCalled();
    });

    it("refuses without a project before starting any proxy", async () => {
      const { withGo, authProxy } = withSource(vi.fn());

      await expect(withGo.ensureGatewayProxy(null)).rejects.toThrow(
        NO_PROJECT_GATEWAY_ERROR,
      );
      expect(authProxy.start).not.toHaveBeenCalled();
      expect(authProxy.startGatewaySession).not.toHaveBeenCalled();
    });
  });

  describe("getCurrentCredentials", () => {
    it("returns the auth host and selected project", async () => {
      deps.authService.getState.mockReturnValue({ currentProjectId: 42 });

      await expect(adapter.getCurrentCredentials()).resolves.toEqual({
        apiHost: "https://app.posthog.com",
        projectId: 42,
      });
    });

    it("returns null when no project is selected", async () => {
      deps.authService.getState.mockReturnValue({ currentProjectId: null });

      await expect(adapter.getCurrentCredentials()).resolves.toBeNull();
    });
  });

  it("builds the default PostHog MCP server routed through the local proxy", async () => {
    const { servers } = await adapter.buildMcpServers(baseCredentials);

    expect(deps.mcpProxy.register).toHaveBeenCalledWith(
      "posthog",
      "https://mcp.posthog.com/mcp",
    );
    expect(servers).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          name: "posthog",
          type: "http",
          url: "http://127.0.0.1:9998/posthog",
          headers: expect.not.arrayContaining([
            expect.objectContaining({ name: "Authorization" }),
          ]),
        }),
      ]),
    );
  });

  it.each(["https://app.dev.posthog.dev", "https://app.dev.posthog.dev."])(
    "routes %s to the dev PostHog MCP",
    async (apiHost) => {
      await adapter.buildMcpServers({ ...baseCredentials, apiHost });

      expect(deps.mcpProxy.register).toHaveBeenCalledWith(
        "posthog",
        "https://mcp.dev.posthog.dev/mcp",
      );
    },
  );

  it("gives a custom instance no PostHog MCP server", async () => {
    configureCustomCloud({
      url: "https://posthog.example.com",
      oauthClientId: "client-id",
    });
    try {
      const { servers } = await adapter.buildMcpServers({
        ...baseCredentials,
        apiHost: "https://posthog.example.com",
      });

      expect(deps.mcpProxy.register).not.toHaveBeenCalledWith(
        "posthog",
        expect.anything(),
      );
      expect(
        servers.find((server) => server.name === "posthog"),
      ).toBeUndefined();
    } finally {
      configureCustomCloud(null);
    }
  });

  it("gives a loopback custom instance no default MCP port either", async () => {
    configureCustomCloud({
      url: "http://localhost:8020",
      oauthClientId: "client-id",
    });
    try {
      const { servers } = await adapter.buildMcpServers({
        ...baseCredentials,
        apiHost: "http://localhost:8020",
      });

      expect(deps.mcpProxy.register).not.toHaveBeenCalledWith(
        "posthog",
        "http://localhost:8787/mcp",
      );
      expect(
        servers.find((server) => server.name === "posthog"),
      ).toBeUndefined();
    } finally {
      configureCustomCloud(null);
    }
  });

  it("identifies as the posthog-code consumer so the MCP server emits UI-app metadata", async () => {
    const { servers } = await adapter.buildMcpServers(baseCredentials);

    const posthogServer = servers.find((s) => s.name === "posthog");
    expect(posthogServer).toBeDefined();
    expect(posthogServer?.headers).toEqual(
      expect.arrayContaining([
        { name: "x-posthog-mcp-consumer", value: "posthog-code" },
      ]),
    );
  });

  it("routes authenticated installed MCP servers through the proxy URL", async () => {
    mockFetch.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          results: [
            {
              id: "inst-2",
              url: "https://remote-mcp.example.com",
              proxy_url: "https://proxy.posthog.com/inst-2/",
              name: "secure-server",
              display_name: "Secure Server",
              auth_type: "oauth",
              is_enabled: true,
              pending_oauth: false,
              needs_reauth: false,
            },
          ],
        }),
    });

    const { servers } = await adapter.buildMcpServers(baseCredentials);

    expect(deps.mcpProxy.register).toHaveBeenCalledWith(
      "installation-inst-2",
      "https://proxy.posthog.com/inst-2/",
      // An auth failure here is about the vendor's credential, not the user's PostHog token.
      { credentialOwner: "installation" },
    );
    expect(servers).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          name: "secure-server",
          url: "http://127.0.0.1:9998/installation-inst-2",
          headers: [],
        }),
      ]),
    );
  });

  it.each(["https://mcp.posthog.com/mcp"])(
    "skips a PostHog MCP installation listed as %s",
    async (url) => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              {
                id: "inst-posthog",
                url,
                proxy_url: "https://proxy.posthog.com/inst-posthog/",
                name: "PostHog",
                auth_type: "oauth",
                is_enabled: true,
                pending_oauth: false,
                needs_reauth: false,
              },
            ],
          }),
      });

      await adapter.buildMcpServers(baseCredentials);

      expect(deps.mcpProxy.register).not.toHaveBeenCalledWith(
        "installation-inst-posthog",
        expect.anything(),
        expect.anything(),
      );
    },
  );

  // A teammate's custom server on that host is listed by its origin alone.
  it.each(["https://mcp.posthog.com/search", "https://mcp.posthog.com"])(
    "keeps another server on the PostHog MCP origin listed as %s",
    async (url) => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              {
                id: "inst-search",
                url,
                proxy_url: "https://proxy.posthog.com/inst-search/",
                name: "Search",
                auth_type: "oauth",
                is_enabled: true,
                pending_oauth: false,
                needs_reauth: false,
              },
            ],
          }),
      });

      await adapter.buildMcpServers(baseCredentials);

      expect(deps.mcpProxy.register).toHaveBeenCalledWith(
        "installation-inst-search",
        "https://proxy.posthog.com/inst-search/",
        { credentialOwner: "installation" },
      );
    },
  );

  it("fetches tool approval states for installations", async () => {
    mockFetch
      .mockResolvedValueOnce({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              {
                id: "inst-3",
                url: "https://tools.example.com",
                proxy_url: "https://proxy.posthog.com/inst-3/",
                name: "tool-server",
                display_name: "Tool Server",
                auth_type: "oauth",
                is_enabled: true,
                pending_oauth: false,
                needs_reauth: false,
              },
            ],
          }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              { tool_name: "read_data", approval_state: "approved" },
              { tool_name: "write_data", approval_state: "do_not_use" },
              { tool_name: "query", approval_state: "needs_approval" },
            ],
          }),
      });

    const { toolApprovals, toolInstallations } =
      await adapter.buildMcpServers(baseCredentials);

    expect(toolApprovals).toEqual({
      "mcp__tool-server__read_data": "approved",
      "mcp__tool-server__write_data": "do_not_use",
      "mcp__tool-server__query": "needs_approval",
    });
    expect(toolInstallations["mcp__tool-server__read_data"]).toEqual({
      installationId: "inst-3",
      toolName: "read_data",
    });
  });

  it("includes runtime servers whose tool policies are loaded", async () => {
    mockFetch
      .mockResolvedValueOnce({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              {
                id: "inst-ready",
                url: "https://ready.example.com",
                proxy_url: "https://proxy.posthog.com/inst-ready/",
                name: "ready-server",
                display_name: "Ready Server",
                auth_type: "oauth",
                is_enabled: true,
                pending_oauth: false,
                needs_reauth: false,
              },
            ],
          }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              { tool_name: "search", approval_state: "needs_approval" },
            ],
          }),
      });

    const configuration = await adapter.getMcpRuntimeConfiguration();

    expect(configuration.servers.map((server) => server.name)).toEqual([
      "posthog",
      "ready-server",
    ]);
    expect(configuration.policies).toEqual([
      expect.objectContaining({
        installationId: "inst-ready",
        toolName: "search",
      }),
    ]);
  });

  it("describes runtime servers so an agent finds them before connecting", async () => {
    mockFetch
      .mockResolvedValueOnce({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              {
                id: "inst-linear",
                url: "https://mcp.linear.app/mcp",
                proxy_url: "https://proxy.posthog.com/inst-linear/",
                name: "Linear",
                display_name: "Linear",
                description: "Manage Linear issues, projects, and workflows.",
                auth_type: "oauth",
                is_enabled: true,
                pending_oauth: false,
                needs_reauth: false,
              },
            ],
          }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              { tool_name: "create_issue", approval_state: "needs_approval" },
            ],
          }),
      });

    const { servers } = await adapter.getMcpRuntimeConfiguration();

    expect(
      servers.find((server) => server.name === "Linear")?.description,
    ).toBe("Manage Linear issues, projects, and workflows.");
    expect(
      servers.find((server) => server.name === "posthog")?.description,
    ).toMatch(/insight/i);
  });

  it("keeps descriptions out of the servers handed to the ACP adapters", async () => {
    // Only pi understands a server description; claude and codex receive this list as ACP
    // session params, which reject fields their schema does not declare.
    const { servers } = await adapter.buildMcpServers(baseCredentials);

    expect(servers.every((server) => !("description" in server))).toBe(true);
  });

  it("omits runtime servers whose tool policies cannot be loaded", async () => {
    mockFetch
      .mockResolvedValueOnce({
        ok: true,
        json: () =>
          Promise.resolve({
            results: [
              {
                id: "inst-4",
                url: "https://broken.example.com",
                proxy_url: "https://proxy.posthog.com/inst-4/",
                name: "broken-server",
                display_name: "Broken Server",
                auth_type: "oauth",
                is_enabled: true,
                pending_oauth: false,
                needs_reauth: false,
              },
            ],
          }),
      })
      .mockResolvedValueOnce({ ok: false, status: 500 })
      .mockResolvedValueOnce({ ok: false, status: 500 });

    const configuration = await adapter.getMcpRuntimeConfiguration();

    expect(configuration.servers.map((server) => server.name)).toEqual([
      "posthog",
    ]);
    expect(configuration.policies).toEqual([]);
  });

  it("configures environment using the current token", async () => {
    const pathBefore = process.env.PATH;

    await adapter.configureProcessEnv({
      credentials: baseCredentials,
      claudeCliPath: "/mock/claude-cli.js",
    });

    expect(process.env.CLAUDE_CODE_EXECUTABLE).toBe("/mock/claude-cli.js");
    expect(process.env.POSTHOG_PROJECT_ID).toBe("1");
    // The node-shim era prepended a shim dir here; PATH must stay untouched.
    expect(process.env.PATH).toBe(pathBefore);
  });

  it.each([
    { sessionType: "impersonated" as const, expected: null },
    { sessionType: "persistent" as const, expected: "test-access-token" },
  ])(
    "returns $expected as the publish token for $sessionType sessions",
    async ({ sessionType, expected }) => {
      deps.authService.getState.mockReturnValue({
        currentProjectId: 1,
        sessionType,
      });

      await expect(adapter.gatewayPublishToken()).resolves.toBe(expected);
    },
  );

  it.each([
    { rtkEnabled: false, expected: "0" },
    { rtkEnabled: true, expected: undefined },
    { rtkEnabled: undefined, expected: undefined },
  ])(
    "pins POSTHOG_RTK for rtkEnabled=$rtkEnabled",
    async ({ rtkEnabled, expected }) => {
      // A stale value from a previous session must not leak into an
      // enabled/default session — the enabled path deletes, not skips.
      process.env.POSTHOG_RTK = "0";

      await adapter.configureProcessEnv({
        credentials: baseCredentials,
        claudeCliPath: "/mock/claude-cli.js",
        rtkEnabled,
      });

      expect(process.env.POSTHOG_RTK).toBe(expected);
    },
  );
});
