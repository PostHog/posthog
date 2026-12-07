import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import {
  type AgentSideConnection,
  RequestError,
} from "@agentclientprotocol/sdk";
import type { HookInput, Options } from "@anthropic-ai/claude-agent-sdk";
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_GATEWAY_MODEL,
  fetchGatewayModels,
} from "../../gateway-models";
import { getSessionJsonlPath } from "./session/jsonl-hydration";

type SdkQueryHandle = {
  interrupt: ReturnType<typeof vi.fn>;
  setModel: ReturnType<typeof vi.fn>;
  setMcpServers: ReturnType<typeof vi.fn>;
  applyFlagSettings: ReturnType<typeof vi.fn>;
  getContextUsage: ReturnType<typeof vi.fn>;
  supportedCommands: ReturnType<typeof vi.fn>;
  initializationResult: ReturnType<typeof vi.fn>;
  close: ReturnType<typeof vi.fn>;
  [Symbol.asyncIterator]: () => AsyncIterator<never>;
};

let nextInitPromise: Promise<unknown> = Promise.resolve({
  result: "success",
  commands: [],
  models: [],
});
let nextSetModel: () => Promise<void> = () => Promise.resolve();

function makeQueryHandle(): SdkQueryHandle {
  return {
    interrupt: vi.fn().mockResolvedValue(undefined),
    setModel: vi.fn().mockImplementation(() => nextSetModel()),
    setMcpServers: vi.fn().mockResolvedValue(undefined),
    applyFlagSettings: vi.fn().mockResolvedValue(undefined),
    getContextUsage: vi.fn().mockResolvedValue({ rawMaxTokens: 0 }),
    supportedCommands: vi.fn().mockResolvedValue([]),
    initializationResult: vi.fn().mockImplementation(() => nextInitPromise),
    close: vi.fn(),
    [Symbol.asyncIterator]: async function* () {
      /* never yields */
    } as never,
  };
}

const createdQueries: SdkQueryHandle[] = [];
const createdQueryOptions: Options[] = [];

vi.mock("@anthropic-ai/claude-agent-sdk", () => ({
  query: vi.fn(({ options }: { options: Options }) => {
    const handle = makeQueryHandle();
    createdQueries.push(handle);
    createdQueryOptions.push(options);
    return handle;
  }),
  getSessionMessages: vi.fn().mockResolvedValue([]),
  listSessions: vi.fn().mockResolvedValue([]),
  createSdkMcpServer: vi.fn(() => ({
    type: "sdk",
    name: "stub",
    instance: {},
  })),
  tool: vi.fn(),
}));

vi.mock("../../gateway-models", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../gateway-models")>();
  return { ...actual, fetchGatewayModels: vi.fn(actual.fetchGatewayModels) };
});

vi.mock("./mcp/tool-metadata", () => ({
  fetchMcpToolMetadata: vi.fn().mockResolvedValue(undefined),
  getCachedMcpTools: vi.fn().mockReturnValue([]),
  getConnectedMcpServerNames: vi.fn().mockReturnValue([]),
  setMcpToolApprovalStates: vi.fn(),
  getMcpToolApprovalState: vi.fn().mockReturnValue("approved"),
  getMcpToolMetadata: vi.fn().mockReturnValue(undefined),
}));

// Returns a truthy stub so the rest of the suite doesn't trip the "cloud run
// registered no local tools" warning.
const createLocalToolsMcpServer = vi.hoisted(() =>
  vi.fn(() => ({ instance: {} })),
);

vi.mock("./mcp/local-tools", () => ({
  createLocalToolsMcpServer,
}));

// Import after the mocks so ClaudeAcpAgent resolves the mocked SDK
const { ClaudeAcpAgent } = await import("./claude-agent");
type Agent = InstanceType<typeof ClaudeAcpAgent>;

function makeAgent(
  extNotification = vi.fn().mockResolvedValue(undefined),
): Agent {
  const client = {
    sessionUpdate: vi.fn().mockResolvedValue(undefined),
    extNotification,
  } as unknown as AgentSideConnection;
  return new ClaudeAcpAgent(client);
}

function getModelConfigOption(response: {
  configOptions?: Array<{ id: string; currentValue?: unknown }> | null;
}) {
  return response.configOptions?.find((opt) => opt.id === "model");
}

function getEffortConfigOption(response: {
  configOptions?: Array<{ id: string; currentValue?: unknown }> | null;
}) {
  return response.configOptions?.find((opt) => opt.id === "effort");
}

// Real temp dirs: createSession validates cwd and SettingsManager reads
// settings from disk; CLAUDE_CONFIG_DIR keeps both away from the real home.
const cwd = mkdtempSync(path.join(os.tmpdir(), "claude-agent-test-cwd-"));
const configDir = mkdtempSync(
  path.join(os.tmpdir(), "claude-agent-test-config-"),
);
const permissionCwd = mkdtempSync(
  path.join(os.tmpdir(), "claude-agent-permission-test-cwd-"),
);
mkdirSync(path.join(permissionCwd, ".claude"), { recursive: true });
writeFileSync(
  path.join(permissionCwd, ".claude", "settings.json"),
  JSON.stringify({ permissions: { allow: ["mcp__posthog__exec"] } }),
);
const savedEnv = {
  ANTHROPIC_BASE_URL: process.env.ANTHROPIC_BASE_URL,
  CLAUDE_CONFIG_DIR: process.env.CLAUDE_CONFIG_DIR,
};

afterAll(() => {
  rmSync(cwd, { recursive: true, force: true });
  rmSync(configDir, { recursive: true, force: true });
  rmSync(permissionCwd, { recursive: true, force: true });
  process.env.ANTHROPIC_BASE_URL = savedEnv.ANTHROPIC_BASE_URL;
  process.env.CLAUDE_CONFIG_DIR = savedEnv.CLAUDE_CONFIG_DIR;
  if (savedEnv.ANTHROPIC_BASE_URL === undefined) {
    delete process.env.ANTHROPIC_BASE_URL;
  }
  if (savedEnv.CLAUDE_CONFIG_DIR === undefined) {
    delete process.env.CLAUDE_CONFIG_DIR;
  }
});

describe("ClaudeAcpAgent session creation", () => {
  beforeEach(() => {
    createdQueries.length = 0;
    createdQueryOptions.length = 0;
    nextInitPromise = Promise.resolve({
      result: "success",
      commands: [],
      models: [],
    });
    nextSetModel = () => Promise.resolve();
    createLocalToolsMcpServer.mockClear();
    // No gateway: fetchGatewayModels returns [] and the requested model is
    // kept as a custom option — mirrors the gateway-outage failure mode.
    delete process.env.ANTHROPIC_BASE_URL;
    process.env.CLAUDE_CONFIG_DIR = configDir;
  });

  async function runPostHogExecPreToolUse(
    options: Options,
    subTool: string,
  ): Promise<string | undefined> {
    const input = {
      session_id: "permission-session",
      transcript_path: "/tmp/transcript",
      cwd: permissionCwd,
      hook_event_name: "PreToolUse",
      tool_name: "mcp__posthog__exec",
      tool_use_id: "toolu_permission",
      tool_input: { command: `call ${subTool} {}` },
    } as HookInput;

    for (const hook of (options.hooks?.PreToolUse ?? []).flatMap(
      (entry) => entry.hooks ?? [],
    )) {
      const result = await hook(input, undefined, {
        signal: new AbortController().signal,
      });
      const decision = (
        result as {
          hookSpecificOutput?: { permissionDecision?: string };
        }
      ).hookSpecificOutput?.permissionDecision;
      if (decision) return decision;
    }

    return undefined;
  }

  it.each(["newSession", "resumeSession", "loadSession"] as const)(
    "disables PR attribution before %s returns",
    async (method) => {
      const agent = makeAgent();
      await agent[method]({
        sessionId: "0197a000-0000-7000-8000-000000000103",
        cwd: permissionCwd,
        mcpServers: [],
        _meta: { taskRunId: "run-pr-attribution" },
      });

      expect(createdQueries[0].applyFlagSettings).toHaveBeenCalledWith({
        attribution: { commit: "", pr: "" },
      });
    },
  );

  it.each(["new", "resume", "load"] as const)(
    "uses the default PostHog exec permission regex for local %s sessions when metadata omits it",
    async (sessionKind) => {
      const agent = makeAgent();
      const sessionIds = {
        new: "0197a000-0000-7000-8000-000000000101",
        resume: "0197a000-0000-7000-8000-000000000102",
        load: "0197a000-0000-7000-8000-000000000103",
      };
      const params = {
        sessionId: sessionIds[sessionKind],
        cwd: permissionCwd,
        mcpServers: [],
        _meta: { taskRunId: `run-permission-${sessionKind}` },
      };

      if (sessionKind === "new") {
        await agent.newSession(params);
      } else if (sessionKind === "resume") {
        await agent.resumeSession(params);
      } else {
        await agent.loadSession(params);
      }

      expect(createdQueryOptions).toHaveLength(1);
      await expect(
        runPostHogExecPreToolUse(
          createdQueryOptions[0] as Options,
          "dashboard-update",
        ),
      ).resolves.toBe("ask");
    },
  );

  it("uses an explicit PostHog exec permission regex instead of the default", async () => {
    const agent = makeAgent();

    await agent.newSession({
      cwd: permissionCwd,
      mcpServers: [],
      _meta: {
        taskRunId: "run-permission-custom",
        posthogExecPermissionRegex: "(^|-)archive(-|$)",
      },
    });

    expect(createdQueryOptions).toHaveLength(1);
    await expect(
      runPostHogExecPreToolUse(
        createdQueryOptions[0] as Options,
        "dashboard-update",
      ),
    ).resolves.toBe("allow");
    await expect(
      runPostHogExecPreToolUse(
        createdQueryOptions[0] as Options,
        "dashboard-archive",
      ),
    ).resolves.toBe("ask");
  });

  it.each(["[", ""])(
    "warns and falls back to the default regex when metadata carries the invalid regex %j",
    async (posthogExecPermissionRegex) => {
      const agent = makeAgent();
      const warnSpy = vi.spyOn(agent.logger, "warn");

      await agent.newSession({
        cwd: permissionCwd,
        mcpServers: [],
        _meta: {
          taskRunId: "run-permission-invalid",
          posthogExecPermissionRegex,
        },
      });

      expect(warnSpy).toHaveBeenCalledWith(
        expect.stringContaining("Invalid posthogExecPermissionRegex"),
        expect.anything(),
      );
      expect(createdQueryOptions).toHaveLength(1);
      await expect(
        runPostHogExecPreToolUse(
          createdQueryOptions[0] as Options,
          "dashboard-update",
        ),
      ).resolves.toBe("ask");
      await expect(
        runPostHogExecPreToolUse(
          createdQueryOptions[0] as Options,
          "dashboard-get",
        ),
      ).resolves.toBe("allow");
    },
  );

  it.each([
    { environment: "local", expectedCloudMode: false },
    { environment: "cloud", expectedCloudMode: true },
  ] as const)(
    "records $environment sessions as cloudMode=$expectedCloudMode",
    async ({ environment, expectedCloudMode }) => {
      const agent = makeAgent();

      await agent.newSession({
        cwd,
        mcpServers: [],
        _meta: { environment, taskRunId: `run-${environment}` },
      });

      expect(
        (agent as unknown as { session: { cloudMode: boolean } }).session
          .cloudMode,
      ).toBe(expectedCloudMode);
    },
  );

  it.each([
    { mode: "background", silentTurn: "0", todoReminder: "off" },
    { mode: "interactive", silentTurn: undefined, todoReminder: undefined },
    { mode: undefined, silentTurn: undefined, todoReminder: undefined },
  ] as const)(
    "sets the CLI check-in reminders for a $mode session",
    async ({ mode, silentTurn, todoReminder }) => {
      vi.stubEnv("CLAUDE_CODE_SILENT_TURN_REMINDER", undefined);
      vi.stubEnv("CLAUDE_CODE_TODO_REMINDER_MODE", undefined);
      try {
        const agent = makeAgent();

        await agent.newSession({
          cwd,
          mcpServers: [],
          _meta: { mode, taskRunId: `run-reminders-${mode}` },
        });

        const env = createdQueryOptions[0]?.env;
        expect(env?.CLAUDE_CODE_SILENT_TURN_REMINDER).toBe(silentTurn);
        expect(env?.CLAUDE_CODE_TODO_REMINDER_MODE).toBe(todoReminder);
      } finally {
        vi.unstubAllEnvs();
      }
    },
  );

  it("passes repository-less mode to the local-tools server", async () => {
    const agent = makeAgent();

    await agent.newSession({
      cwd,
      mcpServers: [],
      _meta: {
        environment: "cloud",
        channelMode: true,
        taskRunId: "run-channel",
      },
    });

    expect(createLocalToolsMcpServer).toHaveBeenCalledWith(
      expect.objectContaining({ cwd }),
      expect.objectContaining({
        environment: "cloud",
        channelMode: true,
      }),
    );
  });

  // The SDK does not carry the model across resume — without an explicit
  // setModel the resumed session silently runs the SDK default (opus).
  it.each([
    {
      name: "applies meta.model to the SDK when resuming",
      sessionId: "0197a000-0000-7000-8000-000000000001",
      model: "claude-fable-5",
      expectedSetModel: "claude-fable-5",
      expectedCurrentValue: "claude-fable-5",
    },
    {
      name: "pins the default model explicitly when resuming without meta.model",
      sessionId: "0197a000-0000-7000-8000-000000000002",
      model: undefined,
      expectedSetModel: "claude-opus-5-5",
      expectedCurrentValue: "claude-opus-5-5",
    },
  ])(
    "$name",
    async ({ sessionId, model, expectedSetModel, expectedCurrentValue }) => {
      const agent = makeAgent();

      const response = await agent.resumeSession({
        sessionId,
        cwd,
        mcpServers: [],
        _meta: { taskRunId: "run-1", model },
      });

      expect(createdQueries).toHaveLength(1);
      expect(createdQueries[0].setModel).toHaveBeenCalledWith(expectedSetModel);
      expect(getModelConfigOption(response)?.currentValue).toBe(
        expectedCurrentValue,
      );
    },
  );

  it.each([{ expectedSetModel: "zai-org/glm-5.2" }])(
    "resumes a run stored on @cf/zai-org/glm-5.2 as $expectedSetModel on the gateway",
    async ({ expectedSetModel }) => {
      vi.mocked(fetchGatewayModels).mockResolvedValueOnce([]);
      const client = {
        sessionUpdate: vi.fn().mockResolvedValue(undefined),
        extNotification: vi.fn().mockResolvedValue(undefined),
      } as unknown as AgentSideConnection;
      const agent = new ClaudeAcpAgent(client, {
        gatewayEnv: {
          anthropicBaseUrl: "http://gateway.test",
          anthropicAuthToken: "token",
          openaiBaseUrl: "http://gateway.test/v1",
          openaiApiKey: "token",
        },
      });

      const response = await agent.resumeSession({
        sessionId: "0197a000-0000-7000-8000-000000000021",
        cwd,
        mcpServers: [],
        _meta: { taskRunId: "run-glm", model: "@cf/zai-org/glm-5.2" },
      });

      expect(createdQueries).toHaveLength(1);
      expect(createdQueries[0].setModel).toHaveBeenCalledWith(expectedSetModel);
      expect(getModelConfigOption(response)?.currentValue).toBe(
        expectedSetModel,
      );
    },
  );

  it("reads the model list from the gateway for an own-subscription session", async () => {
    vi.mocked(fetchGatewayModels).mockImplementationOnce(async (options) =>
      options?.gatewayUrl === "http://gateway.test"
        ? [
            {
              id: "claude-opus-5-5",
              owned_by: "anthropic",
              context_window: 1_000_000,
              supports_streaming: true,
              supports_vision: true,
              allowed: true,
            },
            {
              id: "zai-org/glm-5.3",
              owned_by: "zai",
              context_window: 200_000,
              supports_streaming: true,
              supports_vision: false,
              allowed: true,
              api_shapes: ["anthropic-messages"],
            },
          ]
        : [],
    );
    const client = {
      sessionUpdate: vi.fn().mockResolvedValue(undefined),
      extNotification: vi.fn().mockResolvedValue(undefined),
    } as unknown as AgentSideConnection;
    const agent = new ClaudeAcpAgent(client, {
      machineAuth: { oauthToken: "subscription-token" },
      modelsGatewayUrl: "http://gateway.test",
    });

    const response = await agent.newSession({
      cwd,
      mcpServers: [],
      _meta: { taskRunId: "run-subscription", model: "claude-opus-5-5" },
    });

    expect(fetchGatewayModels).toHaveBeenCalledWith({
      gatewayUrl: "http://gateway.test",
      authToken: undefined,
      projectId: undefined,
    });
    expect(getModelConfigOption(response)).toMatchObject({
      currentValue: "claude-opus-5-5",
      options: [
        expect.objectContaining({
          value: "claude-opus-5-5",
          description: "Context: 1,000,000 tokens",
        }),
      ],
    });
  });

  it("reads the Django model list for an own-subscription session, ignoring plan locks", async () => {
    const listModels = vi.fn().mockResolvedValue([
      {
        id: "claude-opus-5-5",
        owned_by: "anthropic",
        context_window: 1_000_000,
        supports_streaming: true,
        supports_vision: true,
        allowed: false,
        restriction_reason: "paid_plan_required",
      },
    ]);
    const client = {
      sessionUpdate: vi.fn().mockResolvedValue(undefined),
      extNotification: vi.fn().mockResolvedValue(undefined),
    } as unknown as AgentSideConnection;
    const agent = new ClaudeAcpAgent(client, {
      machineAuth: { oauthToken: "subscription-token" },
      listModels,
    });

    const response = await agent.newSession({
      cwd,
      mcpServers: [],
      _meta: { taskRunId: "run-subscription", model: "claude-opus-5-5" },
    });

    expect(listModels).toHaveBeenCalledOnce();
    expect(getModelConfigOption(response)).toMatchObject({
      currentValue: "claude-opus-5-5",
      options: [expect.not.objectContaining({ _meta: expect.anything() })],
    });
  });

  it.each([
    {
      start: undefined,
      startEnv: undefined,
      next: "200k",
      nextEnv: "1",
      cli: 200_000,
    },
    { start: "200k", startEnv: "1", next: "1m", nextEnv: "0", cli: 1_000_000 },
  ] as const)(
    "switches a $start session to $next and reads the window from the CLI",
    async ({ start, startEnv, next, nextEnv, cli }) => {
      vi.mocked(fetchGatewayModels).mockResolvedValueOnce([
        {
          id: "claude-opus-5-5",
          owned_by: "anthropic",
          context_window: 200_000,
          supports_streaming: true,
          supports_vision: true,
          allowed: true,
        },
      ]);
      const agent = makeAgent();
      const { sessionId } = await agent.newSession({
        cwd,
        mcpServers: [],
        _meta: {
          taskRunId: `run-context-${next}`,
          model: "claude-opus-5-5",
          contextWindow: start,
        },
      });
      expect(createdQueryOptions[0]?.env?.CLAUDE_CODE_DISABLE_1M_CONTEXT).toBe(
        startEnv,
      );
      const query = createdQueries[0];
      query?.getContextUsage.mockResolvedValue({ rawMaxTokens: cli });

      const updated = await agent.setSessionConfigOption({
        sessionId,
        configId: "context_window",
        value: next,
      });

      expect(query?.applyFlagSettings).toHaveBeenCalledWith({
        env: { CLAUDE_CODE_DISABLE_1M_CONTEXT: nextEnv },
      });
      expect(
        (agent as unknown as { session: { lastContextWindowSize?: number } })
          .session.lastContextWindowSize,
      ).toBe(cli);
      expect(
        updated.configOptions.find((opt) => opt.id === "context_window"),
      ).toMatchObject({ currentValue: next });
    },
  );

  // The shared claude settings file is cross-session state: the session's own
  // pick must win over it, with the file only as a fallback.
  it.each([
    {
      name: "prefers meta.model over the settings file model",
      sessionId: "0197a000-0000-7000-8000-000000000011",
      settingsModel: "claude-opus-4-8",
      model: "claude-fable-5",
      expectedSetModel: "claude-fable-5",
      expectedCurrentValue: "claude-fable-5",
    },
    {
      name: "falls back to the settings file model without meta.model",
      sessionId: "0197a000-0000-7000-8000-000000000012",
      settingsModel: "claude-fable-5",
      model: undefined,
      expectedSetModel: "claude-fable-5",
      expectedCurrentValue: "claude-fable-5",
    },
  ])(
    "$name",
    async ({
      sessionId,
      settingsModel,
      model,
      expectedSetModel,
      expectedCurrentValue,
    }) => {
      const settingsPath = path.join(configDir, "settings.json");
      writeFileSync(settingsPath, JSON.stringify({ model: settingsModel }));
      try {
        const agent = makeAgent();

        const response = await agent.resumeSession({
          sessionId,
          cwd,
          mcpServers: [],
          _meta: { taskRunId: "run-1", ...(model ? { model } : {}) },
        });

        expect(createdQueries).toHaveLength(1);
        expect(createdQueries[0].setModel).toHaveBeenCalledWith(
          expectedSetModel,
        );
        expect(getModelConfigOption(response)?.currentValue).toBe(
          expectedCurrentValue,
        );
      } finally {
        rmSync(settingsPath, { force: true });
      }
    },
  );

  it.each([
    {
      name: "pins the gateway default explicitly at spawn so it never rides the floating SDK alias",
      model: undefined,
      expectsWarn: false,
    },
    {
      name: "warns and falls back to the default when a Codex model reaches the Claude adapter",
      model: "gpt-5.5",
      expectsWarn: true,
    },
  ])("newSession $name", async ({ model, expectsWarn }) => {
    const agent = makeAgent();
    const warnSpy = vi.spyOn(agent.logger, "warn");

    const response = await agent.newSession({
      cwd,
      mcpServers: [],
      _meta: { taskRunId: "run-new", ...(model ? { model } : {}) },
    });

    expect(createdQueries[0].setModel).toHaveBeenCalledWith(
      DEFAULT_GATEWAY_MODEL,
    );
    expect(getModelConfigOption(response)?.currentValue).toBe(
      DEFAULT_GATEWAY_MODEL,
    );
    if (expectsWarn) {
      expect(warnSpy).toHaveBeenCalledWith(
        expect.stringContaining(
          "Incompatible model requested on Claude adapter",
        ),
        expect.objectContaining({ requestedModel: model }),
      );
    } else {
      expect(warnSpy).not.toHaveBeenCalled();
    }
  });

  it("does not expose effort controls when a new session starts with Kimi K3", async () => {
    const agent = makeAgent();

    const response = await agent.newSession({
      cwd,
      mcpServers: [],
      _meta: { taskRunId: "run-kimi", model: "moonshotai/kimi-k3" },
    });

    expect(getModelConfigOption(response)?.currentValue).toBe(
      "moonshotai/kimi-k3",
    );
    expect(getEffortConfigOption(response)).toBeUndefined();
  });

  // The timeout *message* (RequestError "... timed out after ...") is covered
  // by claude-agent.refresh.test.ts. Here we cover the leak fix on the
  // new-session and resume paths: any init failure must close the query so the
  // CLI subprocess can't leak and be multiplied by the retry loop.
  it("closes the query and rethrows when new-session init fails", async () => {
    const failedInit = Promise.reject(new Error("init boom"));
    failedInit.catch(() => {});
    nextInitPromise = failedInit;
    const agent = makeAgent();

    await expect(
      agent.newSession({
        cwd,
        mcpServers: [],
        _meta: { taskRunId: "run-init-fail-new" },
      }),
    ).rejects.toThrow("Session initialization failed");

    expect(createdQueries[0]?.close).toHaveBeenCalledTimes(1);
  });

  it.each([
    {
      kind: "new",
      log: "Session initialization failed",
      message: "Session initialization timed out after 30000ms",
    },
    {
      kind: "resume",
      log: "Session resumption failed",
      message: "Session resumption timed out after 30000ms",
    },
  ] as const)(
    "logs diagnostics and closes the query when $kind session init times out",
    async ({ kind, log, message }) => {
      vi.useFakeTimers();
      try {
        nextInitPromise = new Promise(() => {});
        const agent = makeAgent();
        const errorSpy = vi.spyOn(agent.logger, "error");
        const sessionId = "0197a000-0000-7000-8000-0000000000fd";
        const transcript = '{"type":"user","message":"test"}\n';
        if (kind === "resume") {
          const transcriptPath = getSessionJsonlPath(sessionId, cwd);
          mkdirSync(path.dirname(transcriptPath), { recursive: true });
          writeFileSync(transcriptPath, transcript);
        }
        const params = {
          sessionId,
          cwd,
          mcpServers: [],
          _meta: {
            taskRunId: `run-init-timeout-${kind}`,
            model: "claude-opus-5",
          },
        };

        const promise =
          kind === "new"
            ? agent.newSession(params)
            : agent.resumeSession(params);
        promise.catch(() => {});

        await vi.waitFor(() => {
          expect(createdQueries[0]?.initializationResult).toHaveBeenCalledTimes(
            1,
          );
        });
        await vi.advanceTimersByTimeAsync(30_001);

        const silentCli = {
          lines: 0,
          hasPartialLine: false,
          msSinceLastLine: null,
          lastMessageType: null,
        };
        await expect(promise).rejects.toBeInstanceOf(RequestError);
        await expect(promise).rejects.toMatchObject({
          data: expect.objectContaining({ cliOutput: silentCli }),
        });
        expect(createdQueries[0]?.close).toHaveBeenCalledTimes(1);
        expect(errorSpy).toHaveBeenCalledWith(
          log,
          expect.objectContaining({
            initializationPhase: "sdk_initialization",
            timeoutMs: 30_000,
            cliOutput: silentCli,
            initMs: expect.any(Number),
            requestedModel: "claude-opus-5",
            gatewayConfigured: false,
            ...(kind === "resume"
              ? { transcriptBytes: Buffer.byteLength(transcript) }
              : {}),
            errorDetail: expect.objectContaining({ message }),
          }),
        );
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each([
    {
      name: "a new session whose model switch never answers",
      kind: "new",
      setModel: () => new Promise<void>(() => {}),
      error: "Session model switch timed out after 30000ms",
    },
    {
      name: "a resumed session whose model switch never answers",
      kind: "resume",
      setModel: () => new Promise<void>(() => {}),
      error: "Session model switch timed out after 30000ms",
    },
    {
      name: "a new session whose model switch fails",
      kind: "new",
      setModel: () => Promise.reject(new Error("set model boom")),
      error: "Session model switch failed",
    },
  ] as const)(
    "rejects and closes the query for $name",
    async ({ kind, setModel, error }) => {
      vi.useFakeTimers();
      try {
        nextSetModel = setModel;
        const agent = makeAgent();
        const errorSpy = vi.spyOn(agent.logger, "error");
        const params = {
          sessionId: "0197a000-0000-7000-8000-0000000000fe",
          cwd,
          mcpServers: [],
          _meta: { taskRunId: `run-set-model-${kind}` },
        };

        const promise =
          kind === "new"
            ? agent.newSession(params)
            : agent.resumeSession(params);
        promise.catch(() => {});

        await vi.waitFor(() => {
          expect(createdQueries[0]?.setModel).toHaveBeenCalledTimes(1);
        });
        await vi.advanceTimersByTimeAsync(61_001);

        await expect(promise).rejects.toThrow(error);
        expect(createdQueryOptions[0]?.abortController?.signal.aborted).toBe(
          true,
        );
        expect(createdQueries[0]?.close).toHaveBeenCalledTimes(1);
        expect(errorSpy).toHaveBeenCalledWith(
          "Session configuration failed",
          expect.objectContaining({
            startupStep: "model switch",
            errorDetail: expect.objectContaining({ message: error }),
          }),
        );
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("retries a failed model switch once and keeps the session", async () => {
    vi.useFakeTimers();
    try {
      let attempts = 0;
      nextSetModel = () =>
        attempts++ === 0
          ? Promise.reject(new Error("set model boom"))
          : Promise.resolve();
      const agent = makeAgent();
      const params = {
        sessionId: "0197a000-0000-7000-8000-0000000000fb",
        cwd,
        mcpServers: [],
        _meta: { taskRunId: "run-set-model-transient" },
      };

      const promise = agent.newSession(params);
      await vi.waitFor(() => {
        expect(createdQueries[0]?.setModel).toHaveBeenCalledTimes(1);
      });
      await vi.advanceTimersByTimeAsync(1_000);

      await expect(promise).resolves.toHaveProperty("sessionId");
      expect(createdQueries).toHaveLength(1);
      expect(createdQueries[0]?.setModel).toHaveBeenCalledTimes(2);
      expect(createdQueries[0]?.close).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("preserves RequestError metadata when naming a rejected startup control", async () => {
    const requestError = new RequestError(42, "set model boom", {
      source: "sdk",
    });
    nextSetModel = () => Promise.reject(requestError);
    const agent = makeAgent();

    const error = await agent
      .resumeSession({
        sessionId: "0197a000-0000-7000-8000-0000000000fc",
        cwd,
        mcpServers: [],
      })
      .catch((caught: unknown) => caught);

    expect(error).toBe(requestError);
    expect(error).toMatchObject({
      code: 42,
      data: { source: "sdk" },
      message: "Session model switch failed: set model boom",
    });
  });

  it("starts a fresh query when retrying failed session configuration", async () => {
    nextSetModel = () => Promise.reject(new Error("set model boom"));
    const agent = makeAgent();
    const params = {
      sessionId: "0197a000-0000-7000-8000-0000000000fd",
      cwd,
      mcpServers: [],
      _meta: { taskRunId: "run-set-model-retry" },
    };

    await expect(agent.resumeSession(params)).rejects.toThrow(
      "Session model switch failed",
    );

    nextSetModel = () => Promise.resolve();
    await expect(agent.resumeSession(params)).resolves.toMatchObject({
      sessionId: params.sessionId,
    });
    expect(createdQueries).toHaveLength(2);
  });

  it("closes the query and rethrows when resume init fails", async () => {
    const failedInit = Promise.reject(new Error("resume boom"));
    failedInit.catch(() => {});
    nextInitPromise = failedInit;
    const agent = makeAgent();

    await expect(
      agent.resumeSession({
        sessionId: "0197a000-0000-7000-8000-0000000000ff",
        cwd,
        mcpServers: [],
        _meta: { taskRunId: "run-init-fail-resume" },
      }),
    ).rejects.toThrow("Session resumption failed");

    expect(createdQueries[0]?.close).toHaveBeenCalledTimes(1);
  });

  it("logs instead of crashing when a model switch cannot update effort flags", async () => {
    const gatewayModel = (id: string, ownedBy: string) => ({
      id,
      owned_by: ownedBy,
      context_window: 200_000,
      supports_streaming: true,
      supports_vision: false,
      allowed: true,
    });
    vi.mocked(fetchGatewayModels).mockResolvedValueOnce([
      gatewayModel("claude-opus-5-5", "anthropic"),
      gatewayModel("moonshotai/kimi-k3.1-pro", "modal"),
    ]);
    const agent = makeAgent();
    const warnSpy = vi.spyOn(agent.logger, "warn");
    const { sessionId } = await agent.newSession({
      cwd,
      mcpServers: [],
      _meta: { taskRunId: "run-effort-flags", model: "claude-opus-5-5" },
    });
    createdQueries[0].applyFlagSettings.mockRejectedValue(
      new Error("query closed"),
    );

    await agent.setSessionConfigOption({
      sessionId,
      configId: "model",
      value: "moonshotai/kimi-k3.1-pro",
    });

    await vi.waitFor(() => {
      expect(warnSpy).toHaveBeenCalledWith("Failed to apply flag settings", {
        error: expect.any(Error),
      });
    });
  });

  it("logs and retries when reporting used PostHog products fails", async () => {
    const extNotification = vi.fn().mockResolvedValue(undefined);
    const agent = makeAgent(extNotification);
    const warnSpy = vi.spyOn(agent.logger, "warn");
    await agent.newSession({
      cwd: permissionCwd,
      mcpServers: [],
      _meta: { taskRunId: "run-resources" },
    });
    extNotification
      .mockReset()
      .mockRejectedValueOnce(new Error("connection closed"));

    const input = {
      session_id: "resources-session",
      transcript_path: "/tmp/transcript",
      cwd: permissionCwd,
      hook_event_name: "PostToolUse",
      tool_name: "mcp__posthog__exec",
      tool_input: { command: "call dashboard-get {}" },
      tool_response: {},
    } as HookInput;
    const hooks = (createdQueryOptions[0].hooks?.PostToolUse ?? []).flatMap(
      (entry) => entry.hooks ?? [],
    );
    for (const hook of hooks) {
      await hook(input, undefined, { signal: new AbortController().signal });
    }

    await vi.waitFor(() => {
      expect(warnSpy).toHaveBeenCalledWith(
        "Failed to report used PostHog products",
        { error: expect.any(Error) },
      );
    });

    for (const hook of hooks) {
      await hook(input, undefined, { signal: new AbortController().signal });
    }
    await vi.waitFor(() => expect(extNotification).toHaveBeenCalledTimes(2));
  });

  it.skipIf(process.platform === "win32")(
    "detects the traceparent hook inside a pinned gateway settings file",
    async () => {
      const client = {
        sessionUpdate: vi.fn().mockResolvedValue(undefined),
        extNotification: vi.fn().mockResolvedValue(undefined),
      } as unknown as AgentSideConnection;
      const agent = new ClaudeAcpAgent(client, {
        gatewayEnv: {
          anthropicBaseUrl: "http://127.0.0.1:1",
          anthropicAuthToken: "tok",
          openaiBaseUrl: "http://127.0.0.1:1/v1",
          openaiApiKey: "tok",
        },
      });

      await agent.newSession({ cwd, mcpServers: [] });

      const settings = createdQueryOptions[0]?.extraArgs?.settings;
      expect(settings?.startsWith(configDir)).toBe(true);
      expect(
        (agent as unknown as { session: { traceparentHookInstalled: boolean } })
          .session.traceparentHookInstalled,
      ).toBe(true);
    },
  );

  it.skipIf(process.platform === "win32")(
    "removes pinned settings on replacement and close, keeping a shared file",
    async () => {
      const client = {
        sessionUpdate: vi.fn().mockResolvedValue(undefined),
        extNotification: vi.fn().mockResolvedValue(undefined),
      } as unknown as AgentSideConnection;
      const agent = new ClaudeAcpAgent(client, {
        gatewayEnv: {
          anthropicBaseUrl: "http://127.0.0.1:1",
          anthropicAuthToken: "tok",
          openaiBaseUrl: "http://127.0.0.1:1/v1",
          openaiApiKey: "tok",
        },
      });
      const settingsOf = (index: number) =>
        String(createdQueryOptions[index]?.extraArgs?.settings);

      const { sessionId } = await agent.newSession({ cwd, mcpServers: [] });
      // Detach the live id so the resume rebuilds the same session.
      const live = agent as unknown as {
        sessionId: string;
        session: { sdkSessionId: string };
      };
      live.sessionId = "detached";
      live.session.sdkSessionId = "detached";
      await agent.resumeSession({ sessionId, cwd, mcpServers: [] });
      expect(settingsOf(1)).toBe(settingsOf(0));
      expect(existsSync(settingsOf(0))).toBe(true);

      await agent.newSession({ cwd, mcpServers: [] });
      expect(existsSync(settingsOf(0))).toBe(false);
      expect(existsSync(settingsOf(2))).toBe(true);

      await agent.closeSession();
      await agent.closeSession();
      expect(existsSync(settingsOf(2))).toBe(false);
    },
  );

  it.skipIf(process.platform === "win32").each(["new", "resume"] as const)(
    "removes pinned settings when %s session init fails",
    async (kind) => {
      let rejectInit!: (error: Error) => void;
      nextInitPromise = new Promise((_, reject) => {
        rejectInit = reject;
      });
      const client = {
        sessionUpdate: vi.fn().mockResolvedValue(undefined),
        extNotification: vi.fn().mockResolvedValue(undefined),
      } as unknown as AgentSideConnection;
      const agent = new ClaudeAcpAgent(client, {
        gatewayEnv: {
          anthropicBaseUrl: "http://127.0.0.1:1",
          anthropicAuthToken: "tok",
          openaiBaseUrl: "http://127.0.0.1:1/v1",
          openaiApiKey: "tok",
        },
      });
      const params = {
        sessionId: "0197a000-0000-7000-8000-0000000000fc",
        cwd,
        mcpServers: [],
      };

      const promise =
        kind === "new" ? agent.newSession(params) : agent.resumeSession(params);
      const rejection = expect(promise).rejects.toBeInstanceOf(Error);
      await vi.waitFor(() => expect(createdQueries).toHaveLength(1));
      const settings = String(createdQueryOptions[0]?.extraArgs?.settings);
      expect(settings.startsWith(configDir)).toBe(true);
      expect(existsSync(settings)).toBe(true);
      rejectInit(new Error("init boom"));
      await rejection;

      expect(existsSync(settings)).toBe(false);
    },
  );

  it.skipIf(process.platform === "win32")(
    "removes pinned settings when startup configuration fails after init",
    async () => {
      let rejectSetModel!: (error: Error) => void;
      nextSetModel = () =>
        new Promise((_, reject) => {
          rejectSetModel = reject;
        });
      const client = {
        sessionUpdate: vi.fn().mockResolvedValue(undefined),
        extNotification: vi.fn().mockResolvedValue(undefined),
      } as unknown as AgentSideConnection;
      const agent = new ClaudeAcpAgent(client, {
        gatewayEnv: {
          anthropicBaseUrl: "http://127.0.0.1:1",
          anthropicAuthToken: "tok",
          openaiBaseUrl: "http://127.0.0.1:1/v1",
          openaiApiKey: "tok",
        },
      });

      const promise = agent.newSession({ cwd, mcpServers: [] });
      const rejection = expect(promise).rejects.toThrow(
        "Session model switch failed",
      );
      await vi.waitFor(() =>
        expect(createdQueries[0]?.setModel).toHaveBeenCalledTimes(1),
      );
      const settings = String(createdQueryOptions[0]?.extraArgs?.settings);
      expect(settings.startsWith(configDir)).toBe(true);
      expect(existsSync(settings)).toBe(true);
      nextSetModel = () => Promise.reject(new Error("set model boom"));
      rejectSetModel(new Error("set model boom"));
      await rejection;

      expect(existsSync(settings)).toBe(false);
    },
  );
});
