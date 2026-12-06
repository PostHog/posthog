import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AcpConnectionConfig } from "./adapters/acp-connection";

const createAcpConnectionMock = vi.hoisted(() =>
  vi.fn(() => ({ cleanup: vi.fn() }) as never),
);

const fetchMock = vi.fn();
vi.stubGlobal("fetch", fetchMock);

vi.mock("./adapters/acp-connection", () => {
  return {
    createAcpConnection: createAcpConnectionMock,
  };
});

import { Agent } from "./agent";

describe("Agent", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    fetchMock.mockResolvedValue({
      ok: true,
      json: vi.fn().mockResolvedValue({
        data: [{ id: "gpt-5.5", owned_by: "openai" }],
      }),
    });
  });

  it("passes reasoning effort through to local Codex options", async () => {
    const agent = new Agent({
      posthog: {
        apiUrl: "https://us.posthog.com",
        getApiKey: vi.fn().mockResolvedValue("pha_token"),
        projectId: 1,
      },
      skipLogPersistence: true,
    });

    await agent.run("task-1", "run-1", {
      adapter: "codex",
      model: "gpt-5.5",
      reasoningEffort: "xhigh",
      repositoryPath: "/tmp/repo",
    });

    expect(createAcpConnectionMock).toHaveBeenCalledTimes(1);
    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(config.codexOptions).toEqual(
      expect.objectContaining({
        model: "gpt-5.5",
        reasoningEffort: "xhigh",
      }),
    );
    expect(config.codexModels).toEqual([
      expect.objectContaining({ id: "gpt-5.5", allowed: true }),
    ]);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({
        headers: {
          Authorization: "Bearer pha_token",
          "X-PostHog-Project-Id": "1",
        },
      }),
    );
  });

  it.each([
    ["an offered version", "gpt-6.2-sol", true, "gpt-6.2-sol"],
    [
      "an older version the gateway still serves",
      "gpt-6-sol",
      true,
      "gpt-6-sol",
    ],
    ["an older version its plan locks", "gpt-6-sol", false, "gpt-6.2-sol"],
    ["a model the gateway no longer lists", "gpt-9-gone", true, "gpt-6.2-sol"],
    [
      "a model only another project's listing serves",
      "gpt-5.5",
      true,
      "gpt-6.2-sol",
    ],
  ])(
    "starts a saved Codex session on %s",
    async (_case, savedModel, olderAllowed, expectedModel) => {
      const version = (id: string, released: string, allowed = true) => ({
        id,
        owned_by: "openai",
        family: "gpt-sol",
        release_date: released,
        allowed,
      });
      fetchMock.mockResolvedValue({
        ok: true,
        json: vi.fn().mockResolvedValue({
          data: [
            version("gpt-6-sol", "2026-09-22", olderAllowed),
            version("gpt-6.1-sol", "2026-09-29"),
            version("gpt-6.2-sol", "2026-11-17"),
          ],
        }),
      });
      const agent = new Agent({
        posthog: {
          apiUrl: "https://us.posthog.com",
          getApiKey: vi.fn().mockResolvedValue(`pha_${_case}`),
          projectId: 1,
        },
        skipLogPersistence: true,
      });

      await agent.run("task-1", "run-1", {
        adapter: "codex",
        model: savedModel,
        repositoryPath: "/tmp/repo",
      });

      const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
        [AcpConnectionConfig],
      ];
      expect(config.codexOptions?.model).toBe(expectedModel);
    },
  );

  it("uses machine authentication for a ChatGPT subscription", async () => {
    const agent = new Agent({ skipLogPersistence: true });

    await agent.run("task-1", "run-1", {
      adapter: "codex",
      codexModelAccess: "own-subscription",
      repositoryPath: "/tmp/repo",
    });

    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(config.codexOptions).toEqual(
      expect.objectContaining({ useMachineAuth: true }),
    );
  });

  it("uses the machine's Claude Code login for an own-subscription session", async () => {
    const agent = new Agent({ skipLogPersistence: true });

    await agent.run("task-1", "run-1", {
      adapter: "claude",
      claudeModelAccess: "own-subscription",
      repositoryPath: "/tmp/repo",
    });

    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(config.claudeMachineAuth).toBeDefined();
    expect(config.claudeGatewayEnv).toBeUndefined();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps gateway auth for a Claude session on PostHog credits", async () => {
    const agent = new Agent({
      posthog: {
        apiUrl: "https://us.posthog.com",
        getApiKey: vi.fn().mockResolvedValue("pha_token"),
        projectId: 1,
      },
      skipLogPersistence: true,
    });

    await agent.run("task-1", "run-1", {
      adapter: "claude",
      claudeModelAccess: "posthog-gateway",
      repositoryPath: "/tmp/repo",
    });

    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(config.claudeMachineAuth).toBeUndefined();
    expect(config.claudeGatewayEnv).toEqual(
      expect.objectContaining({
        anthropicBaseUrl: expect.any(String),
        anthropicAuthToken: "pha_token",
      }),
    );
  });

  it.each(["claude", "codex"] as const)(
    "hands %s the proxy placeholder instead of the OAuth token",
    async (adapter) => {
      const getApiKey = vi.fn().mockResolvedValue("pha_oauth");
      const agent = new Agent({
        posthog: { apiUrl: "https://us.posthog.com", getApiKey, projectId: 1 },
        skipLogPersistence: true,
      });

      await agent.run("__preview__", "run-1", {
        adapter,
        model: adapter === "codex" ? "gpt-5.5" : undefined,
        gatewayUrl: "http://127.0.0.1:4000/tok",
        gatewayApiKey: "posthog-code-auth-proxy",
        codexBaseUrlInConfig: true,
      });

      const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
        [AcpConnectionConfig],
      ];
      expect(JSON.stringify(config)).not.toContain("pha_oauth");
      if (adapter === "claude") {
        expect(config.claudeGatewayEnv).toMatchObject({
          anthropicAuthToken: "posthog-code-auth-proxy",
          openaiApiKey: "posthog-code-auth-proxy",
        });
      } else {
        expect(config.codexOptions).toMatchObject({
          apiKey: "posthog-code-auth-proxy",
          apiBaseUrlInConfig: true,
        });
      }
    },
  );

  it("refuses a gateway URL override without its key", async () => {
    const getApiKey = vi.fn().mockResolvedValue("pha_oauth");
    const agent = new Agent({
      posthog: { apiUrl: "https://us.posthog.com", getApiKey, projectId: 1 },
      skipLogPersistence: true,
    });

    await expect(
      agent.run("__preview__", "run-1", {
        adapter: "claude",
        gatewayUrl: "http://127.0.0.1:4000/tok",
      }),
    ).rejects.toThrow("gatewayUrl override requires gatewayApiKey");
    expect(getApiKey).not.toHaveBeenCalled();
    expect(createAcpConnectionMock).not.toHaveBeenCalled();
  });

  it("ignores a gateway key sent without a gateway URL", async () => {
    const getApiKey = vi.fn().mockResolvedValue("pha_oauth");
    const agent = new Agent({
      posthog: { apiUrl: "https://us.posthog.com", getApiKey, projectId: 1 },
      skipLogPersistence: true,
    });

    await agent.run("__preview__", "run-1", {
      adapter: "claude",
      gatewayApiKey: "stray-key",
    });

    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(JSON.stringify(config)).not.toContain("stray-key");
    expect(config.claudeGatewayEnv).toMatchObject({
      anthropicAuthToken: "pha_oauth",
    });
  });

  it("stops before starting Codex without authentication", async () => {
    const agent = new Agent({ skipLogPersistence: true });

    await expect(
      agent.run("task-1", "run-1", {
        adapter: "codex",
        codexModelAccess: "posthog-gateway",
      }),
    ).rejects.toThrow("Codex authentication is not ready");
    expect(createAcpConnectionMock).not.toHaveBeenCalled();
  });

  it("scopes local Claude sessions to the selected project", async () => {
    const agent = new Agent({
      posthog: {
        apiUrl: "https://us.posthog.com",
        getApiKey: vi.fn().mockResolvedValue("pha_token"),
        projectId: 7,
      },
      skipLogPersistence: true,
    });

    await agent.run("task-1", "run-1", {
      adapter: "claude",
      repositoryPath: "/tmp/repo",
    });

    expect(createAcpConnectionMock).toHaveBeenCalledTimes(1);
    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(config.claudeGatewayEnv?.posthogProjectId).toBe("7");
  });

  it("adds task attribution to direct AI gateway headers", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: vi.fn().mockResolvedValue({
        origin_product: "posthog_code",
        repositories: ["org/repo"],
      }),
    });
    const agent = new Agent({
      posthog: {
        apiUrl: "https://us.posthog.com",
        getApiKey: vi.fn().mockResolvedValue("pha_token"),
        projectId: 7,
      },
      skipLogPersistence: true,
    });

    await agent.run("task-1", "run-1", { adapter: "claude" });

    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    const headers = config.claudeGatewayEnv?.anthropicCustomHeaders ?? "";
    const blob = headers.match(/^X-PostHog-Properties: (.*)$/m)?.[1];
    expect(config.claudeGatewayEnv?.anthropicBaseUrl).toBe(
      "https://ai-gateway.us.posthog.com",
    );
    expect(headers).toContain("X-PostHog-Session-Id: task-1");
    expect(JSON.parse(blob ?? "{}")).toMatchObject({
      task_id: "task-1",
      task_repositories: '["org/repo"]',
      task_execution_environment: "local",
      ai_product: "posthog_code",
      team_id: 7,
    });
  });

  it.each([
    ["claude", { claudeModelAccess: "own-subscription" }],
    ["codex", { codexModelAccess: "own-subscription" }],
  ] as const)(
    "skips the gateway credential on a %s subscription",
    async (adapter, access) => {
      const getApiKey = vi.fn().mockResolvedValue("phx_personal");
      const agent = new Agent({
        posthog: { apiUrl: "https://us.posthog.com", getApiKey, projectId: 1 },
        skipLogPersistence: true,
      });

      await agent.run("task-1", "run-1", {
        adapter,
        ...access,
        repositoryPath: "/tmp/repo",
      });

      expect(createAcpConnectionMock).toHaveBeenCalledTimes(1);
      expect(getApiKey).not.toHaveBeenCalled();
    },
  );

  it("refuses a credential the AI gateway rejects instead of sending it", async () => {
    const agent = new Agent({
      posthog: {
        apiUrl: "https://us.posthog.com",
        getApiKey: vi.fn().mockResolvedValue("phx_personal"),
        projectId: 1,
      },
      skipLogPersistence: true,
    });

    await expect(
      agent.run("task-1", "run-1", { adapter: "claude" }),
    ).rejects.toThrow("The AI gateway accepts only");
    expect(createAcpConnectionMock).not.toHaveBeenCalled();
  });

  it.each(["claude", "codex"] as const)(
    "sends the person's distinct id to the AI gateway on the direct %s route",
    async (adapter) => {
      fetchMock.mockImplementation((url: unknown) =>
        Promise.resolve({
          ok: true,
          json: vi
            .fn()
            .mockResolvedValue(
              String(url).includes("/api/users/@me/")
                ? { distinct_id: "user-distinct-1" }
                : String(url).includes("/v1/models")
                  ? { data: [{ id: "gpt-5.5", owned_by: "openai" }] }
                  : { origin_product: "posthog_code" },
            ),
        }),
      );
      const agent = new Agent({
        posthog: {
          apiUrl: "https://us.posthog.com",
          getApiKey: vi.fn().mockResolvedValue("pha_token"),
          projectId: 7,
        },
        skipLogPersistence: true,
      });

      await agent.run("task-1", "run-1", {
        adapter,
        repositoryPath: "/tmp/repo",
      });

      const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
        [AcpConnectionConfig],
      ];
      if (adapter === "claude") {
        expect(config.claudeGatewayEnv?.anthropicCustomHeaders).toContain(
          "X-PostHog-Distinct-Id: user-distinct-1",
        );
      } else {
        expect(config.codexOptions?.httpHeaders).toMatchObject({
          "X-PostHog-Distinct-Id": "user-distinct-1",
        });
      }
    },
  );

  it("asserts the person's node so the gateway's per-user spend limit applies", async () => {
    fetchMock.mockImplementation((url: unknown) =>
      Promise.resolve({
        ok: true,
        json: vi
          .fn()
          .mockResolvedValue(
            String(url).includes("/api/users/@me/")
              ? { distinct_id: "user-distinct-1" }
              : { origin_product: "posthog_code" },
          ),
      }),
    );
    const agent = new Agent({
      posthog: {
        apiUrl: "https://us.posthog.com",
        getApiKey: vi.fn().mockResolvedValue("pha_token"),
        projectId: 7,
      },
      skipLogPersistence: true,
    });

    await agent.run("task-1", "run-1", { adapter: "claude" });

    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(config.claudeGatewayEnv?.anthropicCustomHeaders).toContain(
      "X-PostHog-User: user-distinct-1",
    );
  });

  it("does not fetch or add task attribution for preview sessions", async () => {
    const agent = new Agent({
      posthog: {
        apiUrl: "https://us.posthog.com",
        getApiKey: vi.fn().mockResolvedValue("pha_token"),
        projectId: 7,
      },
      skipLogPersistence: true,
    });

    await agent.run("__preview__", "run-1", { adapter: "claude" });

    expect(fetchMock).not.toHaveBeenCalledWith(
      expect.stringContaining("/tasks/__preview__/"),
      expect.anything(),
    );
    const [[config]] = createAcpConnectionMock.mock.calls as unknown as [
      [AcpConnectionConfig],
    ];
    expect(config.claudeGatewayEnv?.anthropicCustomHeaders).not.toContain(
      "task_id",
    );
  });
});
