import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type {
  AgentSideConnection,
  CancelNotification,
  InitializeRequest,
  NewSessionRequest,
  PromptRequest,
  ResumeSessionRequest,
} from "@agentclientprotocol/sdk";
import { RequestError } from "@agentclientprotocol/sdk";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type {
  AppServerClientHandlers,
  AppServerRpc,
} from "./app-server-client";
import { AppServerRequestError } from "./app-server-client";
import {
  CodexAppServerAgent,
  shouldAutoAcceptLocalApproval,
} from "./codex-app-server-agent";
import { sandboxPolicyFor } from "./session-config";

vi.mock("node:fs", async (importOriginal) => {
  const actual = await importOriginal<typeof fs>();
  return { ...actual, existsSync: vi.fn(actual.existsSync) };
});

// Required-field invariants the native codex app-server enforces on each request.
const REQUIRED_FIELDS: Record<string, string[]> = {
  "thread/compact/start": ["threadId"],
  "thread/goal/clear": ["threadId"],
  "thread/goal/get": ["threadId"],
  "thread/goal/set": ["threadId"],
  "turn/interrupt": ["threadId", "turnId"],
  "turn/steer": ["threadId", "input", "expectedTurnId"],
};

function requiredFieldMissing(
  method: string,
  params: unknown,
): string | undefined {
  const p = (params ?? {}) as Record<string, unknown>;
  return REQUIRED_FIELDS[method]?.find(
    (f) => p[f] === undefined || p[f] === null || p[f] === "",
  );
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.mocked(fs.existsSync).mockReset();
});

function makeStubRpc(responses: Record<string, unknown>) {
  let handlers: AppServerClientHandlers | undefined;
  const requests: Array<{ method: string; params?: unknown }> = [];

  const rpc: AppServerRpc = {
    async request<T = unknown>(method: string, params?: unknown): Promise<T> {
      requests.push({ method, params });
      // Enforce the schema contract so a dropped required field fails loudly, not as a CI false-green.
      const missing = requiredFieldMissing(method, params);
      if (missing) {
        throw {
          code: -32600,
          message: `Invalid request: missing field \`${missing}\``,
        };
      }
      const response = responses[method];
      if (response instanceof Error) {
        throw response;
      }
      return (
        typeof response === "function"
          ? await response(params)
          : (response ?? {})
      ) as T;
    },
    notify() {},
    async close() {},
  };

  return {
    requests,
    factory(captured: AppServerClientHandlers): AppServerRpc {
      handlers = captured;
      return rpc;
    },
    emit(method: string, params: unknown) {
      handlers?.onNotification?.(method, params);
    },
    invokeRequest(method: string, params: unknown): Promise<unknown> {
      if (!handlers?.onRequest) throw new Error("no onRequest handler");
      return handlers.onRequest(method, params);
    },
    triggerClose() {
      handlers?.onClose?.();
    },
  };
}

function makeFakeClient(
  outcome: unknown = { outcome: "selected", optionId: "allow" },
) {
  const sessionUpdates: unknown[] = [];
  const extNotifications: Array<{ method: string; params: unknown }> = [];
  const client = {
    sessionUpdate: async (notification: unknown) => {
      sessionUpdates.push(notification);
    },
    requestPermission: async () => ({ outcome }),
    extNotification: async (method: string, params: unknown) => {
      extNotifications.push({ method, params });
    },
  } as unknown as AgentSideConnection;
  return { client, sessionUpdates, extNotifications };
}

const init = { protocolVersion: 1 } as unknown as InitializeRequest;

describe("shouldAutoAcceptLocalApproval", () => {
  type AutoApprovalInput = Parameters<typeof shouldAutoAcceptLocalApproval>[0];
  const workspaceWrite = {
    type: "workspaceWrite" as const,
    networkAccess: false,
  };
  const base: AutoApprovalInput = {
    environment: "local" as const,
    mode: "auto",
    sandboxPolicy: workspaceWrite,
    method: "item/commandExecution/requestApproval",
    detail: {},
    hasMcpToolCall: false,
  };

  const cases: Array<{
    input: Partial<AutoApprovalInput>;
    expected: boolean;
  }> = [
    { input: {}, expected: true },
    {
      input: { method: "item/fileChange/requestApproval" },
      expected: true,
    },
    { input: { environment: "cloud" }, expected: false },
    { input: { mode: "plan" }, expected: false },
    {
      input: { sandboxPolicy: { type: "dangerFullAccess" } },
      expected: false,
    },
    { input: { hasMcpToolCall: true }, expected: false },
    { input: { detail: { reason: "needs network" } }, expected: false },
    {
      input: { detail: { networkApprovalContext: {} } },
      expected: false,
    },
    {
      input: {
        detail: {
          additionalPermissions: { network: { enabled: true } },
        },
      },
      expected: false,
    },
    {
      input: { detail: { proposedNetworkPolicyAmendments: [{}] } },
      expected: false,
    },
    {
      input: {
        method: "item/fileChange/requestApproval",
        detail: { grantRoot: "/outside" },
      },
      expected: false,
    },
  ];

  it.each(cases)("returns $expected for $input", ({ input, expected }) => {
    expect(shouldAutoAcceptLocalApproval({ ...base, ...input })).toBe(expected);
  });
});

describe("CodexAppServerAgent", () => {
  const tokenUsage = (last: Record<string, number>) => ({
    tokenUsage: { total: last, last, modelContextWindow: 200_000 },
  });

  it("logs session initialization diagnostics when thread setup fails", async () => {
    const stub = makeStubRpc({
      "thread/start": new Error("thread setup failed"),
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: {
        binaryPath: "/bundle/codex",
        apiBaseUrl: "https://gateway.example.com",
      },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    const errorSpy = vi.spyOn(agent.logger, "error");

    await expect(
      agent.newSession({
        cwd: "/repo",
        _meta: { taskId: "task-1", taskRunId: "run-1" },
      } as unknown as NewSessionRequest),
    ).rejects.toThrow("thread setup failed");

    expect(errorSpy).toHaveBeenCalledWith(
      "Codex app-server session initialization failed",
      expect.objectContaining({
        runtimeAdapter: "codex",
        initializationPhase: "thread/start",
        initMs: expect.any(Number),
        requestedModel: "gpt-5.5",
        gatewayConfigured: true,
        taskId: "task-1",
        taskRunId: "run-1",
        errorDetail: expect.objectContaining({
          message: "thread setup failed",
        }),
      }),
    );
  });

  it("runs initialize -> thread/start -> turn/start and streams agent text", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
      "turn/start": { turn: { id: "turn_1", status: "inProgress" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });

    await agent.initialize(init);
    const session = await agent.newSession({
      cwd: "/repo",
    } as unknown as NewSessionRequest);
    expect(session.sessionId).toBe("thr_1");

    const promptDone = agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "hello" }],
    } as unknown as PromptRequest);

    stub.emit("item/agentMessage/delta", { itemId: "i1", delta: "Hi there" });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });

    const result = await promptDone;
    expect(result.stopReason).toBe("end_turn");
    expect(sessionUpdates).toContainEqual({
      sessionId: "thr_1",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: { type: "text", text: "Hi there" },
      },
    });

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(turnStart?.params).toMatchObject({
      threadId: "thr_1",
      input: [{ type: "text", text: "hello" }],
    });
  });

  it.each([
    { serviceTier: "flex", expected: { serviceTier: "flex" } },
    { serviceTier: undefined, expected: {} },
  ])(
    "sends serviceTier $serviceTier on thread/start",
    async ({ serviceTier, expected }) => {
      const stub = makeStubRpc({
        initialize: {},
        "thread/start": { thread: { id: "thr_1" } },
      });
      const { client } = makeFakeClient();
      const agent = new CodexAppServerAgent(client, {
        processOptions: { binaryPath: "/bundle/codex" },
        model: "gpt-5.5",
        serviceTier,
        rpcFactory: stub.factory,
      });

      await agent.initialize(init);
      await agent.newSession({
        cwd: "/repo",
        _meta: { environment: "cloud" },
      } as unknown as NewSessionRequest);

      const threadStart = stub.requests.find(
        (r) => r.method === "thread/start",
      );
      expect(threadStart?.params).toMatchObject(expected);
      // Unset must omit the key entirely: an explicit null clears the tier codex
      // would otherwise take from its own config.
      expect(Object.hasOwn(threadStart?.params as object, "serviceTier")).toBe(
        serviceTier !== undefined,
      );
    },
  );

  it("surfaces subagent activity while isolating its lifecycle state", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
      "turn/start": { turn: { id: "turn_1", status: "inProgress" } },
    });
    const { client, sessionUpdates, extNotifications } = makeFakeClient();
    const structuredOutputs: Array<Record<string, unknown>> = [];
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
      onStructuredOutput: async (output) => {
        structuredOutputs.push(output);
      },
    });
    const schema = {
      type: "object",
      properties: { source: { type: "string" } },
      required: ["source"],
    };

    await agent.initialize(init);
    await agent.newSession({
      cwd: "/repo",
      _meta: {
        environment: "cloud",
        jsonSchema: schema,
        taskRunId: "run_1",
      },
    } as unknown as NewSessionRequest);
    const promptDone = agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "delegate this" }],
    } as unknown as PromptRequest);
    stub.emit("item/started", {
      threadId: "thr_1",
      turnId: "turn_1",
      item: {
        type: "collabAgentToolCall",
        id: "spawn_1",
        tool: "spawnAgent",
        status: "inProgress",
        senderThreadId: "thr_1",
        receiverThreadIds: ["subagent_1"],
        prompt: "Review the implementation",
      },
    });
    const extNotificationCount = extNotifications.length;

    stub.emit("item/agentMessage/delta", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      itemId: "subagent_message_1",
      delta: "subagent prose",
    });
    stub.emit("item/reasoning/textDelta", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      itemId: "subagent_reasoning_1",
      delta: "subagent reasoning",
    });
    stub.emit("item/completed", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      item: {
        type: "agentMessage",
        id: "subagent_message_1",
        text: '{"source":"child"}',
      },
    });
    stub.emit("item/started", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      item: {
        type: "commandExecution",
        id: "shared_command_id",
        command: "echo child",
        status: "inProgress",
      },
    });
    stub.emit("item/commandExecution/outputDelta", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      itemId: "shared_command_id",
      delta: "child command output",
    });
    stub.emit("thread/tokenUsage/updated", {
      threadId: "subagent_1",
      tokenUsage: {
        total: { totalTokens: 9000 },
        modelContextWindow: 10000,
      },
    });
    stub.emit("item/started", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      item: { type: "contextCompaction", id: "subagent_compaction_1" },
    });
    stub.emit("item/completed", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      item: { type: "contextCompaction", id: "subagent_compaction_1" },
    });
    stub.emit("turn/completed", {
      threadId: "subagent_1",
      turn: { id: "subagent_turn_1", status: "completed" },
    });

    let promptSettled = false;
    void promptDone.then(() => {
      promptSettled = true;
    });
    await Promise.resolve();
    expect({
      extNotifications: extNotifications.length,
      promptSettled,
    }).toEqual({
      extNotifications: extNotificationCount,
      promptSettled: false,
    });

    stub.emit("item/agentMessage/delta", {
      threadId: "thr_1",
      turnId: "turn_1",
      itemId: "message_1",
      delta: "parent response",
    });
    stub.emit("item/completed", {
      threadId: "thr_1",
      turnId: "turn_1",
      item: {
        type: "commandExecution",
        id: "shared_command_id",
        command: "echo parent",
        status: "completed",
        aggregatedOutput: null,
      },
    });
    stub.emit("item/completed", {
      threadId: "thr_1",
      turnId: "turn_1",
      item: {
        type: "agentMessage",
        id: "message_1",
        text: '{"source":"parent"}',
      },
    });
    stub.emit("turn/completed", {
      threadId: "thr_1",
      turn: { id: "turn_1", status: "completed" },
    });

    await expect(promptDone).resolves.toMatchObject({ stopReason: "end_turn" });
    const serializedUpdates = JSON.stringify(sessionUpdates);
    expect(serializedUpdates).toContain("spawn_agent");
    expect(serializedUpdates).toContain("subagent prose");
    expect(serializedUpdates).toContain("subagent reasoning");
    expect(serializedUpdates).toContain("child command output");
    expect(serializedUpdates).toContain(
      "subagent:subagent_1:shared_command_id",
    );
    expect(serializedUpdates).toContain('"parentToolCallId":"spawn_1"');
    expect(serializedUpdates).toContain("parent response");
    expect(structuredOutputs).toEqual([{ source: "parent" }]);
    expect(
      extNotifications.filter(
        (notification) => notification.method === "_posthog/turn_complete",
      ),
    ).toHaveLength(1);
  });

  it.each(["resumeAgent", "sendInput"])(
    "attaches child activity to the current %s call",
    async (collaborationTool) => {
      let turnNumber = 0;
      const stub = makeStubRpc({
        initialize: {},
        "thread/start": { thread: { id: "thr_1" } },
        "turn/start": () => ({
          turn: {
            id: `turn_${++turnNumber}`,
            status: "inProgress",
          },
        }),
      });
      const { client, sessionUpdates } = makeFakeClient();
      const agent = new CodexAppServerAgent(client, {
        processOptions: { binaryPath: "/bundle/codex" },
        model: "gpt-5.5",
        rpcFactory: stub.factory,
      });

      await agent.initialize(init);
      await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

      const firstPrompt = agent.prompt({
        sessionId: "thr_1",
        prompt: [{ type: "text", text: "spawn" }],
      } as unknown as PromptRequest);
      stub.emit("item/started", {
        threadId: "thr_1",
        turnId: "turn_1",
        item: {
          type: "collabAgentToolCall",
          id: "spawn_1",
          tool: "spawnAgent",
          receiverThreadIds: ["subagent_1"],
          status: "inProgress",
        },
      });
      stub.emit("turn/completed", {
        threadId: "thr_1",
        turn: { id: "turn_1", status: "completed" },
      });
      await firstPrompt;

      const secondPrompt = agent.prompt({
        sessionId: "thr_1",
        prompt: [{ type: "text", text: "continue" }],
      } as unknown as PromptRequest);
      const currentCallId = `${collaborationTool}_1`;
      stub.emit("item/started", {
        threadId: "thr_1",
        turnId: "turn_2",
        item: {
          type: "collabAgentToolCall",
          id: currentCallId,
          tool: collaborationTool,
          receiverThreadIds: ["subagent_1"],
          status: "inProgress",
        },
      });
      stub.emit("item/agentMessage/delta", {
        threadId: "subagent_1",
        turnId: "subagent_turn_2",
        itemId: "message_2",
        delta: "continued work",
      });

      expect(JSON.stringify(sessionUpdates)).toContain(
        `"parentToolCallId":"${currentCallId}"`,
      );

      stub.emit("turn/completed", {
        threadId: "thr_1",
        turn: { id: "turn_2", status: "completed" },
      });
      await secondPrompt;
    },
  );

  it("buffers child activity until its parent tool call arrives", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
      "turn/start": { turn: { id: "turn_1", status: "inProgress" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });

    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);
    const promptDone = agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "delegate" }],
    } as unknown as PromptRequest);

    stub.emit("item/agentMessage/delta", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      itemId: "message_1",
      delta: "early child activity",
    });
    expect(JSON.stringify(sessionUpdates)).not.toContain(
      "early child activity",
    );

    stub.emit("item/started", {
      threadId: "thr_1",
      turnId: "turn_1",
      item: {
        type: "collabAgentToolCall",
        id: "spawn_1",
        tool: "spawnAgent",
        receiverThreadIds: ["subagent_1"],
        status: "inProgress",
      },
    });

    const serializedUpdates = JSON.stringify(sessionUpdates);
    expect(serializedUpdates).toContain("early child activity");
    expect(serializedUpdates).toContain('"parentToolCallId":"spawn_1"');
    expect(serializedUpdates.indexOf("spawn_agent")).toBeLessThan(
      serializedUpdates.indexOf("early child activity"),
    );

    stub.emit("turn/completed", {
      threadId: "thr_1",
      turn: { id: "turn_1", status: "completed" },
    });
    await promptDone;
  });

  it.each([
    {
      label: "reads an empty goal",
      prompt: "/goal",
      method: "thread/goal/get",
      response: { goal: null },
      expectedParams: { threadId: "thr_1" },
      expectedText: "No goal set. Usage: `/goal <objective>`",
      expectedGoal: undefined,
    },
    {
      label: "reads an active goal",
      prompt: "/goal",
      method: "thread/goal/get",
      response: { goal: { objective: "Ship the fix", status: "active" } },
      expectedParams: { threadId: "thr_1" },
      expectedText: "Goal active: Ship the fix",
      expectedGoal: undefined,
    },
    {
      label: "sets a goal",
      prompt: "/goal Ship the fix",
      method: "thread/goal/set",
      response: { goal: { objective: "Ship the fix", status: "active" } },
      expectedParams: { threadId: "thr_1", objective: "Ship the fix" },
      expectedText: "Goal set: Ship the fix",
      expectedGoal: { objective: "Ship the fix", status: "active" },
    },
    {
      label: "clears a goal",
      prompt: "/goal clear",
      method: "thread/goal/clear",
      response: { cleared: true },
      expectedParams: { threadId: "thr_1" },
      expectedText: "Goal cleared.",
      expectedGoal: null,
    },
    {
      label: "pauses a goal",
      prompt: "/goal pause",
      method: "thread/goal/set",
      response: { goal: { objective: "Ship the fix", status: "paused" } },
      expectedParams: { threadId: "thr_1", status: "paused" },
      expectedText: "Goal paused: Ship the fix",
      expectedGoal: { objective: "Ship the fix", status: "paused" },
    },
    {
      label: "resumes a goal",
      prompt: "/goal resume",
      method: "thread/goal/set",
      response: { goal: { objective: "Ship the fix", status: "active" } },
      expectedParams: { threadId: "thr_1", status: "active" },
      expectedText: "Goal resumed: Ship the fix",
      expectedGoal: { objective: "Ship the fix", status: "active" },
    },
  ])("$label without starting a model turn", async (testCase) => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      [testCase.method]: testCase.response,
    });
    const { client, sessionUpdates, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);
    const result = await agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: testCase.prompt }],
    } as unknown as PromptRequest);

    expect(result.stopReason).toBe("end_turn");
    expect(stub.requests).toContainEqual({
      method: testCase.method,
      params: testCase.expectedParams,
    });
    expect(
      stub.requests.some((request) => request.method === "turn/start"),
    ).toBe(false);
    expect(sessionUpdates).toContainEqual({
      sessionId: "thr_1",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: { type: "text", text: testCase.expectedText },
      },
    });
    if (testCase.expectedGoal !== undefined) {
      expect(extNotifications).toContainEqual({
        method: "_posthog/codex_goal",
        params: { goal: testCase.expectedGoal },
      });
    }
  });

  it.each([
    {
      label: "completes",
      prompt: "/compact keep the test plan",
      status: "completed",
      stopReason: "end_turn",
      boundaries: 1,
      expectedStatus: undefined,
    },
    {
      label: "fails",
      prompt: "/compact",
      status: "failed",
      stopReason: "refusal",
      boundaries: 0,
      expectedStatus: { sessionId: "thr_1", status: "compacting_failed" },
    },
    {
      label: "hits a fatal model error",
      prompt: "/compact",
      status: "error",
      stopReason: "end_turn",
      boundaries: 0,
      expectedStatus: {
        sessionId: "thr_1",
        status: "compacting_failed",
        error: "The model could not summarize this conversation.",
      },
    },
    {
      label: "is cancelled",
      prompt: "/compact",
      status: "cancel",
      stopReason: "cancelled",
      boundaries: 0,
      expectedStatus: {
        sessionId: "thr_1",
        status: "compacting",
        isComplete: true,
      },
    },
  ])(
    "/compact owns the native compaction turn when it $label",
    async (testCase) => {
      vi.useFakeTimers();
      try {
        const stub = makeStubRpc({
          "thread/start": { thread: { id: "thr_1" } },
          "thread/compact/start": {},
          "turn/interrupt": {},
        });
        const { client, extNotifications } = makeFakeClient();
        const agent = new CodexAppServerAgent(client, {
          processOptions: { binaryPath: "/bundle/codex" },
          rpcFactory: stub.factory,
        });

        await agent.newSession({
          cwd: "/repo",
        } as unknown as NewSessionRequest);
        const done = agent.prompt({
          sessionId: "thr_1",
          prompt: [{ type: "text", text: testCase.prompt }],
        } as unknown as PromptRequest);
        await vi.advanceTimersByTimeAsync(0);
        stub.emit("turn/started", {
          threadId: "thr_1",
          turn: { id: "turn_c" },
        });
        stub.emit("item/started", {
          threadId: "thr_1",
          item: { type: "contextCompaction", id: "c1" },
        });
        if (testCase.status === "error") {
          stub.emit("error", {
            threadId: "thr_1",
            turnId: "turn_c",
            willRetry: false,
            error: {
              message: JSON.stringify({
                error: {
                  message: "The model could not summarize this conversation.",
                  type: "invalid_request_error",
                },
              }),
            },
          });
        } else if (testCase.status === "cancel") {
          await agent.cancel({ sessionId: "thr_1" });
          expect(stub.requests).toContainEqual({
            method: "turn/interrupt",
            params: { threadId: "thr_1", turnId: "turn_c" },
          });
        } else {
          if (testCase.status === "completed") {
            stub.emit("item/completed", {
              threadId: "thr_1",
              item: { type: "contextCompaction", id: "c1" },
            });
          }
          stub.emit("turn/completed", {
            threadId: "thr_1",
            turn: { id: "turn_c", status: testCase.status },
          });
          await vi.advanceTimersByTimeAsync(250);
        }

        await expect(done).resolves.toMatchObject({
          stopReason: testCase.stopReason,
          ...(testCase.status === "error"
            ? { _meta: { compactionFailed: true } }
            : {}),
        });
        expect(stub.requests).toContainEqual({
          method: "thread/compact/start",
          params: { threadId: "thr_1" },
        });
        expect(
          stub.requests.some((request) => request.method === "turn/start"),
        ).toBe(false);
        expect(
          extNotifications.filter(
            (n) => n.method === "_posthog/compact_boundary",
          ),
        ).toHaveLength(testCase.boundaries);
        if (testCase.expectedStatus) {
          expect(extNotifications).toContainEqual({
            method: "_posthog/status",
            params: testCase.expectedStatus,
          });
        }
        expect(
          extNotifications.some(
            (n) => n.method === "_posthog/background_turn_started",
          ),
        ).toBe(false);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each([
    { label: "steered into a running turn", steer: true },
    { label: "sent during a background goal turn", steer: false },
  ])(
    "declines /compact $label without interrupting the turn",
    async (testCase) => {
      const stub = makeStubRpc({
        "thread/start": { thread: { id: "thr_1" } },
        "turn/start": { turn: { id: "turn_1", status: "inProgress" } },
      });
      const { client, sessionUpdates } = makeFakeClient();
      const agent = new CodexAppServerAgent(client, {
        processOptions: { binaryPath: "/bundle/codex" },
        rpcFactory: stub.factory,
      });
      await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);
      if (testCase.steer) {
        void agent.prompt({
          sessionId: "thr_1",
          prompt: [{ type: "text", text: "long task" }],
        } as unknown as PromptRequest);
      }
      stub.emit("turn/started", { threadId: "thr_1", turn: { id: "turn_1" } });

      const result = await agent.prompt({
        sessionId: "thr_1",
        prompt: [{ type: "text", text: "/compact" }],
        ...(testCase.steer ? { _meta: { steer: true } } : {}),
      } as unknown as PromptRequest);

      expect(result).toMatchObject(
        testCase.steer
          ? { _meta: { steer: false, steerDeclineCause: "turn_not_steerable" } }
          : { stopReason: "end_turn" },
      );
      expect(
        stub.requests.some(
          (request) => request.method === "thread/compact/start",
        ),
      ).toBe(false);
      expect(JSON.stringify(sessionUpdates)).toContain(
        "Run /compact again when this turn ends.",
      );
    },
  );

  it("refuses a prompt sent during a background goal turn that fails", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "turn/start": { turn: { id: "turn_2" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);
    stub.emit("turn/started", { threadId: "thr_1", turn: { id: "turn_1" } });

    const done = agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "hello" }],
    } as unknown as PromptRequest);
    await vi.waitFor(() =>
      expect(stub.requests.some((r) => r.method === "turn/start")).toBe(true),
    );
    await new Promise((resolve) => setImmediate(resolve));
    stub.emit("turn/completed", {
      threadId: "thr_1",
      turn: { id: "turn_1", status: "failed", error: { message: "boom" } },
    });

    await expect(done).resolves.toMatchObject({ stopReason: "refusal" });
  });

  it("handles a goal command wrapped in hidden cold-resume context", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "thread/goal/get": {
        goal: { objective: "Ship the fix", status: "paused" },
      },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    await agent.prompt({
      sessionId: "thr_1",
      prompt: [
        {
          type: "text",
          text: "Previous conversation context",
          _meta: { ui: { hidden: true } },
        },
        { type: "text", text: "/goal" },
        {
          type: "text",
          text: "Respond to the user above",
          _meta: { ui: { hidden: true } },
        },
      ],
    } as unknown as PromptRequest);

    expect(stub.requests).toContainEqual({
      method: "thread/goal/get",
      params: { threadId: "thr_1" },
    });
    expect(
      stub.requests.some((request) => request.method === "turn/start"),
    ).toBe(false);
    expect(sessionUpdates).toContainEqual({
      sessionId: "thr_1",
      update: {
        sessionUpdate: "user_message_chunk",
        content: { type: "text", text: "/goal" },
      },
    });
  });

  it("does not echo hidden retry blocks into conversation history", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

    const done = agent.prompt({
      sessionId: "t",
      prompt: [
        { type: "text", text: "visible" },
        {
          type: "text",
          text: "hidden retry",
          _meta: { ui: { hidden: true } },
        },
      ],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const userMessages = (
      sessionUpdates as Array<{
        update?: { sessionUpdate?: string; content?: unknown };
      }>
    ).filter((update) => update.update?.sessionUpdate === "user_message_chunk");
    expect(userMessages).toHaveLength(1);
    expect(userMessages[0]?.update).toMatchObject({
      content: { type: "text", text: "visible" },
    });
  });

  it("reports a steered goal command as accepted so the host does not redeliver it", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "thread/goal/get": {
        goal: { objective: "Ship the fix", status: "active" },
      },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    const result = await agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "/goal" }],
      _meta: { steer: true },
    } as unknown as PromptRequest);

    expect(result).toMatchObject({ _meta: { steer: true } });
    expect(stub.requests).toContainEqual({
      method: "thread/goal/get",
      params: { threadId: "thr_1" },
    });
  });

  it("restores a persisted goal when starting a replacement thread", async () => {
    const restoredGoal = { objective: "Ship the fix", status: "paused" };
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "thread/goal/set": { goal: restoredGoal },
    });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/repo",
      _meta: { nativeGoal: restoredGoal },
    } as unknown as NewSessionRequest);

    expect(stub.requests).toContainEqual({
      method: "thread/goal/set",
      params: { threadId: "thr_1", ...restoredGoal },
    });
    expect(extNotifications).toContainEqual({
      method: "_posthog/codex_goal",
      params: { goal: restoredGoal },
    });
  });

  it("interrupts a native goal turn that was already queued when paused", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "thread/goal/set": {
        goal: { objective: "Ship the fix", status: "paused" },
      },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    await agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "/goal pause" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "goal_tick_1" } });
    await Promise.resolve();

    expect(stub.requests).toContainEqual({
      method: "turn/interrupt",
      params: { threadId: "thr_1", turnId: "goal_tick_1" },
    });
  });

  it("reports the lifecycle of a native goal turn as background generation", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
    });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    stub.emit("turn/started", { turn: { id: "goal_tick_1" } });
    stub.emit("turn/completed", {
      turn: { id: "goal_tick_1", status: "completed" },
    });
    await Promise.resolve();

    expect(extNotifications).toContainEqual({
      method: "_posthog/background_turn_started",
      params: { sessionId: "thr_1" },
    });
    expect(extNotifications).toContainEqual({
      method: "_posthog/background_turn_complete",
      params: { sessionId: "thr_1", stopReason: "end_turn" },
    });
  });

  it("interrupts a native goal turn that started before it was paused", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "thread/goal/set": {
        goal: { objective: "Ship the fix", status: "paused" },
      },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);
    stub.emit("turn/started", { turn: { id: "goal_tick_1" } });

    await agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "/goal pause" }],
    } as unknown as PromptRequest);

    expect(stub.requests).toContainEqual({
      method: "turn/interrupt",
      params: { threadId: "thr_1", turnId: "goal_tick_1" },
    });
  });

  it("retries queued goal cancellation after an interrupt failure", async () => {
    let interruptAttempts = 0;
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "thread/goal/set": {
        goal: { objective: "Ship the fix", status: "paused" },
      },
      "turn/interrupt": () => {
        interruptAttempts++;
        if (interruptAttempts === 1) {
          throw new Error("interrupt failed");
        }
        return {};
      },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    await agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "/goal pause" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "goal_tick_1" } });
    await Promise.resolve();
    await Promise.resolve();
    stub.emit("turn/started", { turn: { id: "goal_tick_2" } });
    await Promise.resolve();

    expect(
      stub.requests.filter((request) => request.method === "turn/interrupt"),
    ).toEqual([
      {
        method: "turn/interrupt",
        params: { threadId: "thr_1", turnId: "goal_tick_1" },
      },
      {
        method: "turn/interrupt",
        params: { threadId: "thr_1", turnId: "goal_tick_2" },
      },
    ]);
  });

  it("includes buffered command output when completion omits aggregatedOutput", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });

    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    stub.emit("item/commandExecution/outputDelta", {
      itemId: "cmd_1",
      delta: "https://github.com/PostHog/posthog/p",
    });
    stub.emit("item/commandExecution/outputDelta", {
      itemId: "cmd_1",
      delta: "ull/12345\n",
    });
    stub.emit("item/completed", {
      item: {
        type: "commandExecution",
        id: "cmd_1",
        command: "gh pr create --draft",
        status: "completed",
        aggregatedOutput: null,
      },
    });

    expect(sessionUpdates).toContainEqual({
      sessionId: "thr_1",
      update: {
        sessionUpdate: "tool_call_update",
        toolCallId: "cmd_1",
        status: "completed",
        content: [
          {
            type: "content",
            content: {
              type: "text",
              text: "https://github.com/PostHog/posthog/pull/12345\n",
            },
          },
        ],
      },
    });
  });

  it("enriches an MCP tool-call approval with the structured posthog channel", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const permissionToolCalls: unknown[] = [];
    const client = {
      sessionUpdate: async () => {},
      requestPermission: async (params: { toolCall: unknown }) => {
        permissionToolCalls.push(params.toolCall);
        return { outcome: { outcome: "selected", optionId: "allow" } };
      },
      extNotification: async () => {},
    } as unknown as AgentSideConnection;

    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    // Cloud session with a gated sub-tool — the local hands-off and
    // non-matching auto-accepts would otherwise skip the prompt entirely.
    await agent.newSession({
      cwd: "/repo",
      _meta: { environment: "cloud" },
    } as unknown as NewSessionRequest);

    // The MCP tool call item arrives first, then codex approves it via a command-execution request.
    stub.emit("item/started", {
      item: {
        type: "mcpToolCall",
        id: "m1",
        server: "posthog",
        tool: "exec",
        arguments: { command: "call dashboard-delete {}" },
      },
    });
    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      {
        itemId: "m1",
        command: 'Allow the posthog MCP server to run tool "exec"?',
      },
    );

    expect(decision).toEqual({ decision: "accept" });
    expect(permissionToolCalls).toHaveLength(1);
    expect(permissionToolCalls[0]).toMatchObject({
      toolCallId: "m1",
      kind: "other",
      rawInput: { command: "call dashboard-delete {}" },
      _meta: {
        posthog: {
          toolName: "mcp__posthog__exec",
          mcp: { server: "posthog", tool: "exec" },
        },
      },
    });
  });

  it("auto-accepts a PostHog exec approval for a sub-tool the permission regex does not gate", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const requestPermission = vi.fn();
    const client = {
      sessionUpdate: async () => {},
      requestPermission,
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    await agent.newSession({
      cwd: "/repo",
      _meta: { environment: "cloud" },
    } as unknown as NewSessionRequest);

    stub.emit("item/started", {
      item: {
        type: "mcpToolCall",
        id: "m1",
        server: "posthog",
        tool: "exec",
        arguments: { command: "call execute-sql {}" },
      },
    });
    const commandDecision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      {
        itemId: "m1",
        command: 'Allow the posthog MCP server to run tool "exec"?',
      },
    );
    const elicitationDecision = await stub.invokeRequest(
      "mcpServer/elicitation/request",
      {
        threadId: "thr_1",
        turnId: "turn_1",
        serverName: "posthog",
        mode: "form",
        message: 'Allow the posthog MCP server to run tool "exec"?',
      },
    );

    expect(commandDecision).toEqual({ decision: "accept" });
    expect(elicitationDecision).toMatchObject({ action: "accept" });
    expect(requestPermission).not.toHaveBeenCalled();
  });

  it("auto-accepts repository tools from the built-in local MCP server in auto mode", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const requestPermission = vi.fn();
    const client = {
      sessionUpdate: async () => {},
      requestPermission,
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    await agent.newSession({
      cwd: "/repo",
      _meta: {
        environment: "cloud",
        channelMode: true,
        permissionMode: "auto",
      },
    } as unknown as NewSessionRequest);

    stub.emit("item/started", {
      item: {
        type: "mcpToolCall",
        id: "m1",
        server: "posthog-code-tools",
        tool: "clone_repo",
        arguments: { repo: "PostHog/posthog" },
      },
    });
    const decision = await stub.invokeRequest("mcpServer/elicitation/request", {
      threadId: "thr_1",
      turnId: "turn_1",
      serverName: "posthog-code-tools",
      mode: "form",
      message:
        'Allow the posthog-code-tools MCP server to run tool "clone_repo"?',
    });

    expect(decision).toMatchObject({ action: "accept" });
    expect(requestPermission).not.toHaveBeenCalled();
  });

  // The inverse of the auto-accept above: outside the hands-off modes a
  // repository tool must still go through the permission prompt.
  it("prompts for repository tools outside hands-off modes", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const requestPermission = vi.fn(async () => ({
      outcome: { outcome: "selected", optionId: "decline" },
    }));
    const client = {
      sessionUpdate: async () => {},
      requestPermission,
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    await agent.newSession({
      cwd: "/repo",
      _meta: {
        environment: "cloud",
        channelMode: true,
        permissionMode: "read-only",
      },
    } as unknown as NewSessionRequest);

    stub.emit("item/started", {
      item: {
        type: "mcpToolCall",
        id: "m1",
        server: "posthog-code-tools",
        tool: "clone_repo",
        arguments: { repo: "PostHog/posthog" },
      },
    });
    const decision = await stub.invokeRequest("mcpServer/elicitation/request", {
      threadId: "thr_1",
      turnId: "turn_1",
      serverName: "posthog-code-tools",
      mode: "form",
      message:
        'Allow the posthog-code-tools MCP server to run tool "clone_repo"?',
    });

    expect(requestPermission).toHaveBeenCalledOnce();
    expect(decision).toMatchObject({ action: "decline" });
  });

  it("auto-accepts a gated PostHog exec sub-tool in local hands-off modes", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const requestPermission = vi.fn();
    const client = {
      sessionUpdate: async () => {},
      requestPermission,
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    // Local session in codex's default hands-off "auto" mode.
    await agent.newSession({
      cwd: "/repo",
      _meta: { environment: "local" },
    } as unknown as NewSessionRequest);

    stub.emit("item/started", {
      item: {
        type: "mcpToolCall",
        id: "m1",
        server: "posthog",
        tool: "exec",
        arguments: { command: "call dashboard-delete {}" },
      },
    });
    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      {
        itemId: "m1",
        command: 'Allow the posthog MCP server to run tool "exec"?',
      },
    );

    expect(decision).toEqual({ decision: "accept" });
    expect(requestPermission).not.toHaveBeenCalled();
  });

  it("enriches the MCP elicitation approval (posthog exec) from the in-flight tool call", async () => {
    // codex gates PostHog `exec` behind a generic elicitation (serverName only, no tool/args);
    // the adapter correlates it to the in-flight mcpToolCall so the real tool + command render.
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const permissionToolCalls: Array<Record<string, unknown>> = [];
    const client = {
      sessionUpdate: async () => {},
      requestPermission: async (params: {
        toolCall: Record<string, unknown>;
      }) => {
        permissionToolCalls.push(params.toolCall);
        return { outcome: { outcome: "selected", optionId: "accept" } };
      },
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    await agent.newSession({
      cwd: "/repo",
      _meta: { environment: "cloud" },
    } as unknown as NewSessionRequest);

    stub.emit("item/started", {
      item: {
        type: "mcpToolCall",
        id: "m1",
        server: "posthog",
        tool: "exec",
        arguments: { command: "call dashboard-delete {}" },
      },
    });
    const decision = await stub.invokeRequest("mcpServer/elicitation/request", {
      threadId: "thr_1",
      turnId: "turn_1",
      serverName: "posthog",
      mode: "form",
      message: 'Allow the posthog MCP server to run tool "exec"?',
    });

    expect(decision).toMatchObject({ action: "accept" });
    expect(permissionToolCalls[0]).toMatchObject({
      toolCallId: "posthog:elicitation",
      rawInput: { command: "call dashboard-delete {}" },
      _meta: {
        posthog: {
          toolName: "mcp__posthog__exec",
          mcp: { server: "posthog", tool: "exec" },
        },
      },
    });
  });

  function makeApprovalAgent(chooseOptionId = "allow") {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
    });
    const permissionToolCalls: Array<Record<string, unknown>> = [];
    const permissionOptions: Array<
      Array<{ optionId?: string; kind?: string }>
    > = [];
    const client = {
      sessionUpdate: async () => {},
      requestPermission: async (params: {
        toolCall: Record<string, unknown>;
        options: Array<{ optionId?: string; kind?: string }>;
      }) => {
        permissionToolCalls.push(params.toolCall);
        permissionOptions.push(params.options);
        return { outcome: { outcome: "selected", optionId: chooseOptionId } };
      },
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/bundle/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    return { agent, stub, permissionToolCalls, permissionOptions };
  }

  it("routes a non-MCP command approval to an execute permission (kind + command body)", async () => {
    // kind:"execute" + command text content makes the host render ExecutePermission (not the fallback).
    const { agent, stub, permissionToolCalls } = makeApprovalAgent();
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    await stub.invokeRequest("item/commandExecution/requestApproval", {
      itemId: "c1",
      command: "rm -rf build",
    });

    expect(permissionToolCalls).toHaveLength(1);
    expect(permissionToolCalls[0]).toEqual({
      toolCallId: "c1",
      title: "rm -rf build",
      kind: "execute",
      content: [
        { type: "content", content: { type: "text", text: "rm -rf build" } },
      ],
    });
  });

  it("surfaces Allow-always and echoes codex's execpolicy amendment decision verbatim", async () => {
    const { agent, stub, permissionOptions } =
      makeApprovalAgent("allow_always");
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    // codex offers the command-prefix allowlist decision for this approval. Exact
    // 0.140 wire shape: serde renames only the VARIANT to camelCase, the field
    // stays snake_case, and ExecPolicyAmendment is transparent over a string array.
    const amendment = {
      acceptWithExecpolicyAmendment: {
        execpolicy_amendment: ["pnpm", "test"],
      },
    };
    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      {
        itemId: "c1",
        command: "pnpm test",
        availableDecisions: ["accept", amendment, "decline"],
      },
    );

    expect(permissionOptions[0].map((o) => o.kind)).toContain("allow_always");
    // Picking it echoes codex's own decision entry verbatim (same reference, no remapping).
    expect((decision as { decision: unknown }).decision).toBe(amendment);
  });

  it("surfaces Allow-always for the session-scoped command decision", async () => {
    const { agent, stub, permissionOptions } =
      makeApprovalAgent("allow_always");
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      {
        itemId: "c1",
        command: "pnpm test",
        availableDecisions: ["accept", "acceptForSession", "decline"],
      },
    );

    expect(permissionOptions[0].map((o) => o.kind)).toContain("allow_always");
    expect(decision).toEqual({ decision: "acceptForSession" });
  });

  it.each([
    { action: "allow", kind: "allow_always", label: "Allow" },
    { action: "deny", kind: "reject_always", label: "Block" },
  ])(
    "preserves the native network $action decision",
    async ({ action, kind, label }) => {
      const { agent, stub, permissionOptions } = makeApprovalAgent("network_1");
      await agent.initialize(init);
      await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

      const amendment = {
        applyNetworkPolicyAmendment: {
          network_policy_amendment: { host: "example.com", action },
        },
      };
      const decision = await stub.invokeRequest(
        "item/commandExecution/requestApproval",
        {
          itemId: "network-1",
          command: "curl https://example.com",
          networkApprovalContext: { host: "example.com", protocol: "https" },
          availableDecisions: ["accept", amendment, "decline"],
        },
      );

      expect(permissionOptions[0]).toContainEqual({
        optionId: "network_1",
        kind,
        name: `${label} example.com for future requests`,
        _meta: { preservePermissionMode: true },
      });
      expect((decision as { decision: unknown }).decision).toBe(amendment);
    },
  );

  it.each([
    null,
    { network_policy_amendment: null },
    { network_policy_amendment: { host: "example.com", action: "unknown" } },
    { network_policy_amendment: { action: "allow" } },
  ])("does not grant an invalid network decision %j", async (payload) => {
    const { agent, stub, permissionOptions } = makeApprovalAgent("network_1");
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      {
        itemId: "network-1",
        command: "curl https://example.com",
        availableDecisions: [
          "accept",
          { applyNetworkPolicyAmendment: payload },
          "decline",
        ],
      },
    );

    expect(permissionOptions[0].map((option) => option.optionId)).not.toContain(
      "network_1",
    );
    expect(decision).toEqual({ decision: "decline" });
  });

  it("omits Allow-always when codex offers no remember decision for a command", async () => {
    const { agent, stub, permissionOptions } = makeApprovalAgent("allow");
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      { itemId: "c1", command: "ls" },
    );

    expect(permissionOptions[0].map((o) => o.kind)).not.toContain(
      "allow_always",
    );
    expect(permissionOptions[0].map((o) => o.optionId)).toEqual([
      "allow",
      "reject",
      "reject_with_feedback",
    ]);
    expect(decision).toEqual({ decision: "accept" });
  });

  it("always offers Allow-always on file changes and answers acceptForSession", async () => {
    const { agent, stub, permissionOptions } =
      makeApprovalAgent("allow_always");
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    // File-change approvals carry no availableDecisions, but codex always
    // accepts the session-scoped decision for them.
    const decision = await stub.invokeRequest(
      "item/fileChange/requestApproval",
      {
        itemId: "f1",
        changes: [{ path: "src/a.ts", diff: "@@ -1 +1 @@\n-old\n+new\n" }],
      },
    );

    expect(permissionOptions[0].map((o) => o.kind)).toContain("allow_always");
    expect(decision).toEqual({ decision: "acceptForSession" });
  });

  it("honors an explicit file-change decision list without a remember option", async () => {
    const { agent, stub, permissionOptions } = makeApprovalAgent("allow");
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    const decision = await stub.invokeRequest(
      "item/fileChange/requestApproval",
      {
        itemId: "f1",
        changes: [{ path: "src/a.ts", diff: "@@ -1 +1 @@\n-old\n+new\n" }],
        availableDecisions: ["accept", "decline"],
      },
    );

    expect(permissionOptions[0].map((o) => o.kind)).not.toContain(
      "allow_always",
    );
    expect(decision).toEqual({ decision: "accept" });
  });

  it("reject-with-feedback declines and steers the user's guidance into the running turn", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
      "turn/start": { turn: { id: "turn_1" } },
      // codex rotates the turn id on steer.
      "turn/steer": { turnId: "turn_2" },
    });
    const offeredOptions: Array<Array<{ optionId?: string; kind?: string }>> =
      [];
    const client = {
      sessionUpdate: async () => {},
      requestPermission: async (params: {
        options: Array<{ optionId?: string; kind?: string }>;
      }) => {
        offeredOptions.push(params.options);
        return {
          outcome: { outcome: "selected", optionId: "reject_with_feedback" },
          _meta: { customInput: "use the SDK instead of shelling out" },
        };
      },
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);
    // Start a turn so there's a live turnId for the steer to target.
    const done = agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "turn_1" } });

    // codex asks to run a command mid-turn; user rejects with guidance.
    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      { itemId: "c1", command: "rm -rf build" },
    );

    expect(decision).toEqual({ decision: "decline" });
    const feedbackOpt = offeredOptions[0].find(
      (o) => o.optionId === "reject_with_feedback",
    );
    expect(feedbackOpt).toBeTruthy();
    // The guidance was steered into the running turn as a follow-up message.
    const steer = stub.requests.find((r) => r.method === "turn/steer");
    expect((steer?.params as { expectedTurnId?: string })?.expectedTurnId).toBe(
      "turn_1",
    );

    // The rotated turn id from the steer response was adopted: a second
    // rejection targets turn_2, not the dead turn_1.
    await new Promise((r) => setImmediate(r));
    await stub.invokeRequest("item/commandExecution/requestApproval", {
      itemId: "c2",
      command: "rm -rf dist",
    });
    const steers = stub.requests.filter((r) => r.method === "turn/steer");
    expect(
      (steers[1]?.params as { expectedTurnId?: string })?.expectedTurnId,
    ).toBe("turn_2");

    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;
  });

  it("declines instead of aborting the turn when the host cancels an approval with a reason", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/start": { thread: { id: "thr_1" } },
      "turn/start": { turn: { id: "turn_1" } },
      "turn/steer": { turnId: "turn_2" },
    });
    const client = {
      sessionUpdate: async () => {},
      requestPermission: async () => ({
        outcome: { outcome: "cancelled" },
        _meta: { message: "The tool needs approval in PostHog." },
      }),
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "turn_1" } });

    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      { itemId: "c1", command: "ls" },
    );

    expect({
      decision,
      steered: stub.requests.find((r) => r.method === "turn/steer")?.params,
    }).toEqual({
      decision: { decision: "decline" },
      steered: expect.objectContaining({
        input: [
          expect.objectContaining({
            text: "The tool needs approval in PostHog.",
          }),
        ],
        expectedTurnId: "turn_1",
      }),
    });

    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;
  });

  it("routes a non-MCP file-change approval to an edit permission (kind + diff + locations)", async () => {
    const { agent, stub, permissionToolCalls } = makeApprovalAgent();
    await agent.initialize(init);
    await agent.newSession({ cwd: "/repo" } as unknown as NewSessionRequest);

    await stub.invokeRequest("item/fileChange/requestApproval", {
      itemId: "f1",
      changes: [{ path: "src/a.ts", diff: "@@ -1 +1 @@\n-old\n+new\n" }],
    });

    expect(permissionToolCalls).toHaveLength(1);
    const tc = permissionToolCalls[0];
    expect(tc.kind).toBe("edit");
    expect(tc.locations).toEqual([{ path: "src/a.ts" }]);
    // A diff content block so the host's EditPermission renders the change.
    expect(Array.isArray(tc.content)).toBe(true);
    expect((tc.content as Array<{ type?: string }>)[0]?.type).toBe("diff");
  });

  it.each([
    [
      "passes outputSchema to turn/start",
      {
        type: "object",
        properties: { repo: { type: "string" }, note: { type: "string" } },
        required: ["repo"],
      },
      true,
    ],
    [
      "omits outputSchema for a dictionary schema",
      {
        type: "object",
        properties: {
          repo: { type: "string" },
          note: { type: "string" },
          labels: { type: "object", additionalProperties: { type: "string" } },
        },
        required: ["repo"],
      },
      false,
    ],
  ])(
    "%s and fires onStructuredOutput without synthetic nulls",
    async (_, schema, sendsOutputSchema) => {
      const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
      const { client } = makeFakeClient();
      const outputs: Array<Record<string, unknown>> = [];
      const agent = new CodexAppServerAgent(client, {
        processOptions: { binaryPath: "/x/codex" },
        rpcFactory: stub.factory,
        onStructuredOutput: async (o) => {
          outputs.push(o);
        },
      });

      await agent.newSession({
        cwd: "/r",
        _meta: { jsonSchema: schema },
      } as unknown as NewSessionRequest);
      const done = agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "pick a repo" }],
      } as unknown as PromptRequest);

      // The schema-constrained final message is pure JSON.
      stub.emit("item/completed", {
        item: {
          type: "agentMessage",
          id: "a1",
          text: '{"repo":"posthog/posthog","note":null}',
        },
      });
      stub.emit("turn/completed", { turn: { status: "completed" } });
      await done;

      const turnStart = stub.requests.find((r) => r.method === "turn/start");
      if (sendsOutputSchema) {
        expect(turnStart?.params).toMatchObject({
          outputSchema: { required: ["repo", "note"] },
        });
      } else {
        expect(turnStart?.params).not.toHaveProperty("outputSchema");
      }
      expect(outputs).toEqual([{ repo: "posthog/posthog" }]);
    },
  );

  it("injects task instructions and mcp_servers into thread/start", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: {
        binaryPath: "/x/codex",
        developerInstructions: "Codex guidance.",
      },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/r",
      _meta: {
        systemPrompt: "You are a repo selector.",
        permissionMode: "bypassPermissions",
        posthogExecPermissionRegex: "delete|destroy",
      },
      mcpServers: [
        {
          name: "posthog",
          command: "node",
          args: ["server.js"],
          env: [{ name: "TOKEN", value: "abc" }],
        },
      ],
    } as unknown as NewSessionRequest);

    const threadStart = stub.requests.find((r) => r.method === "thread/start");
    expect(threadStart?.params).toMatchObject({
      developerInstructions: "Codex guidance.\n\nYou are a repo selector.",
      config: {
        mcp_servers: {
          posthog: {
            command: "node",
            args: ["server.js"],
            env: { TOKEN: "abc" },
            tools: { exec: { approval_mode: "prompt" } },
          },
        },
      },
    });
  });

  it("uses the default PostHog exec prompt policy when session metadata omits the regex", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/r",
      mcpServers: [
        {
          name: "posthog",
          command: "node",
          args: ["server.js"],
        },
      ],
    } as unknown as NewSessionRequest);

    const threadStart = stub.requests.find((r) => r.method === "thread/start");
    expect(threadStart?.params).toMatchObject({
      config: {
        mcp_servers: {
          posthog: {
            tools: { exec: { approval_mode: "prompt" } },
          },
        },
      },
    });
  });

  it.each(["[", ""])(
    "falls back to the default regex when session metadata carries the invalid regex %j",
    async (posthogExecPermissionRegex) => {
      const stub = makeStubRpc({
        initialize: {},
        "thread/start": { thread: { id: "thr_1" } },
      });
      const requestPermission = vi.fn().mockResolvedValue({
        outcome: { outcome: "selected", optionId: "allow" },
      });
      const client = {
        sessionUpdate: async () => {},
        requestPermission,
        extNotification: async () => {},
      } as unknown as AgentSideConnection;
      const agent = new CodexAppServerAgent(client, {
        processOptions: { binaryPath: "/bundle/codex" },
        model: "gpt-5.5",
        rpcFactory: stub.factory,
      });
      await agent.initialize(init);
      await agent.newSession({
        cwd: "/repo",
        _meta: { environment: "cloud", posthogExecPermissionRegex },
      } as unknown as NewSessionRequest);

      stub.emit("item/started", {
        item: {
          type: "mcpToolCall",
          id: "m1",
          server: "posthog",
          tool: "exec",
          arguments: { command: "call execute-sql {}" },
        },
      });
      const nonMatching = await stub.invokeRequest(
        "item/commandExecution/requestApproval",
        { itemId: "m1", command: "exec" },
      );
      stub.emit("item/started", {
        item: {
          type: "mcpToolCall",
          id: "m2",
          server: "posthog",
          tool: "exec",
          arguments: { command: "call dashboard-delete {}" },
        },
      });
      const matching = await stub.invokeRequest(
        "item/commandExecution/requestApproval",
        { itemId: "m2", command: "exec" },
      );

      // The default destructive-verbs regex applies: execute-sql auto-accepts
      // without a prompt, dashboard-delete relays for approval.
      expect(nonMatching).toEqual({ decision: "accept" });
      expect(matching).toEqual({ decision: "accept" });
      expect(requestPermission).toHaveBeenCalledTimes(1);
    },
  );

  it("dedupes a system prompt contained in developerInstructions", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: {
        binaryPath: "/x/codex",
        developerInstructions: "Be a careful engineer.\n\nUse RTK.",
      },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/r",
      _meta: { systemPrompt: { append: "Be a careful engineer." } },
    } as unknown as NewSessionRequest);

    const threadStart = stub.requests.find((r) => r.method === "thread/start");
    expect(
      (threadStart?.params as { developerInstructions?: string })
        .developerInstructions,
    ).toBe("Be a careful engineer.\n\nUse RTK.");
  });

  // "env" is the cloud sandbox path (per-sandbox provisioning); "option" is
  // the desktop path, where the mount travels per-session to avoid racing on
  // shared process.env.
  it.each(["env", "option"] as const)(
    "appends the context-wiki instructions when a mount exists (via %s)",
    async (source) => {
      const mount = fs.mkdtempSync(path.join(os.tmpdir(), "context-wiki-"));
      if (source === "env") {
        process.env.POSTHOG_CONTEXT_LAYER_PATH = mount;
      }
      try {
        const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
        const { client } = makeFakeClient();
        const agent = new CodexAppServerAgent(client, {
          processOptions: {
            binaryPath: "/x/codex",
            developerInstructions: "Codex base guidance.",
            ...(source === "option" && {
              contextWiki: { path: mount, commitsPath: "/commits/" },
            }),
          },
          rpcFactory: stub.factory,
        });

        await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

        const threadStart = stub.requests.find(
          (r) => r.method === "thread/start",
        );
        const instructions = (
          threadStart?.params as { developerInstructions?: string }
        ).developerInstructions;
        expect(instructions).toContain("Codex base guidance.");
        expect(instructions).toContain("# Context Wiki");
        expect(instructions).toContain(mount);
      } finally {
        delete process.env.POSTHOG_CONTEXT_LAYER_PATH;
      }
    },
  );

  it("appends a distinct {append} systemPrompt to developerInstructions", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: {
        binaryPath: "/x/codex",
        developerInstructions: "Codex base guidance.",
      },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/r",
      _meta: { systemPrompt: { append: "Task: fix the bug." } },
    } as unknown as NewSessionRequest);

    const threadStart = stub.requests.find((r) => r.method === "thread/start");
    expect(
      (threadStart?.params as { developerInstructions?: string })
        .developerInstructions,
    ).toBe("Codex base guidance.\n\nTask: fix the bug.");
  });

  it("honors the host's initial _meta.permissionMode (read-only) in turn/start", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: { permissionMode: "read-only" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    // read-only maps to approvalPolicy "untrusted" (mirrors codex-acp).
    expect(
      (turnStart?.params as { approvalPolicy?: string }).approvalPolicy,
    ).toBe("untrusted");
  });

  it("maps bypassPermissions to Codex full-access", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: { permissionMode: "bypassPermissions" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(
      (turnStart?.params as { approvalPolicy?: string }).approvalPolicy,
    ).toBe("never");
    expect(
      (turnStart?.params as { sandboxPolicy?: unknown }).sandboxPolicy,
    ).toEqual({ type: "dangerFullAccess" });
  });

  it("keeps a tool-only cloud run read-only and unapproved whatever the mode", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex", toolOnly: true },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: { permissionMode: "bypassPermissions", environment: "cloud" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    const params = turnStart?.params as {
      sandboxPolicy?: unknown;
      approvalPolicy?: string;
    };
    expect([params.approvalPolicy, params.sandboxPolicy]).toEqual([
      "never",
      { type: "readOnly", networkAccess: false },
    ]);
  });

  it("applies a read-only sandboxPolicy + approvalPolicy when the picker is Plan", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    await agent.setSessionConfigOption({
      configId: "mode",
      value: "plan",
      sessionId: "t",
    } as never);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    const params = turnStart?.params as {
      sandboxPolicy?: unknown;
      approvalPolicy?: string;
      collaborationMode?: unknown;
    };
    // Plan engages codex's plan collaboration AND blocks edits via a read-only sandbox.
    expect(params.collaborationMode).toEqual({
      mode: "plan",
      settings: { model: "gpt-5.5" },
    });
    expect(params.sandboxPolicy).toEqual({
      type: "readOnly",
      networkAccess: true,
    });
    expect(params.approvalPolicy).toBe("on-request");
  });

  it("restores the editable sandbox on auto turns (codex turn overrides are sticky)", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    // Default mode is "auto" → editing allowed. A prior plan/read-only turn's
    // readOnly sandbox persists on the thread, so auto must state its sandbox.
    await agent.newSession({
      cwd: "/r",
      _meta: { environment: "local" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    const params = turnStart?.params as {
      sandboxPolicy?: unknown;
      approvalPolicy?: string;
      collaborationMode?: unknown;
    };
    expect(params.sandboxPolicy).toEqual(sandboxPolicyFor("auto"));
    expect(params.approvalPolicy).toBe("on-request");
    // Default collaboration is pushed every turn so switching back from Plan reverts.
    expect(params.collaborationMode).toEqual({
      mode: "default",
      settings: { model: "gpt-5.5" },
    });
  });

  it("folds the session's additional directories into a workspaceWrite sandbox", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      additionalDirectories: ["/extra"],
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    const policy = (turnStart?.params as { sandboxPolicy?: { type?: string } })
      .sandboxPolicy;
    // Only the workspaceWrite shape carries writable roots; danger needs none.
    if (policy?.type === "workspaceWrite") {
      expect(policy).toEqual({
        type: "workspaceWrite",
        networkAccess: false,
        writableRoots: ["/r", "/extra"],
      });
    } else {
      expect(policy).toEqual({ type: "dangerFullAccess" });
    }
  });

  it("skips the sandbox override entirely on cloud (a managed sandbox would panic)", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: { environment: "cloud" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(
      (turnStart?.params as { sandboxPolicy?: unknown }).sandboxPolicy,
    ).toBeUndefined();
    expect(
      (turnStart?.params as { approvalPolicy?: string }).approvalPolicy,
    ).toBe("on-request");
  });

  it("returns mode + model + thought_level configOptions and emits config_option_update", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "model/list": {
        data: [
          {
            id: "gpt-5.5",
            model: "gpt-5.5",
            displayName: "GPT-5.5",
            hidden: false,
            supportedReasoningEfforts: [
              { reasoningEffort: "low" },
              { reasoningEffort: "high" },
            ],
          },
        ],
      },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    const session = await agent.newSession({
      cwd: "/r",
    } as unknown as NewSessionRequest);
    const opts = (session.configOptions ?? []) as any[];
    expect(opts.map((o) => o.category)).toEqual([
      "mode",
      "model",
      "thought_level",
    ]);
    expect(
      opts.find((o) => o.category === "mode").options.map((x: any) => x.value),
    ).toEqual(["plan", "read-only", "auto", "full-access"]);
    expect(
      opts
        .find((o) => o.category === "thought_level")
        .options.map((x: any) => x.value),
    ).toEqual(["low", "high"]);
    expect(
      sessionUpdates.some(
        (u: any) => u.update?.sessionUpdate === "config_option_update",
      ),
    ).toBe(true);
  });

  it("drops Claude models from the picker and falls back to the codex effort map when model/list reports none", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "model/list": {
        data: [
          {
            id: "gpt-5.5",
            model: "gpt-5.5",
            displayName: "GPT-5.5",
            hidden: false,
            // The PostHog gateway populates no efforts (defaultReasoningEffort:"none").
            supportedReasoningEfforts: [],
          },
          {
            // The gateway also serves Claude models — they must not leak into the picker.
            id: "claude-opus-4-8",
            model: "claude-opus-4-8",
            hidden: false,
            supportedReasoningEfforts: [],
          },
        ],
      },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    const session = await agent.newSession({
      cwd: "/r",
    } as unknown as NewSessionRequest);
    const opts = (session.configOptions ?? []) as any[];

    expect(
      opts.find((o) => o.category === "model").options.map((x: any) => x.value),
    ).toEqual(["gpt-5.5"]);
    // No live efforts → shared codex map, which exposes xhigh for the gpt-5.5 family.
    expect(
      opts
        .find((o) => o.category === "thought_level")
        .options.map((x: any) => x.value),
    ).toContain("xhigh");
  });

  it("setSessionConfigOption switches the model and re-emits config", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const res = await agent.setSessionConfigOption({
      configId: "model",
      value: "gpt-6",
      sessionId: "t",
    } as any);
    const modelOpt = (res.configOptions as any[]).find(
      (o) => o.category === "model",
    );
    expect(modelOpt.currentValue).toBe("gpt-6");
  });

  it("restricts read-only mode via sandboxPolicy without inventing turn/start params", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    await agent.setSessionConfigOption({
      configId: "mode",
      value: "read-only",
      sessionId: "t",
    } as any);

    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "look around" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(turnStart?.params).toMatchObject({
      approvalPolicy: "untrusted",
      sandboxPolicy: { type: "readOnly" },
    });
    // Not a codex turn/start param — the app-server would silently ignore it.
    expect(turnStart?.params).not.toHaveProperty("activePermissionProfile");
  });

  it("resumeSession resumes the existing thread and returns configOptions", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t1" } },
      "thread/resume": { thread: { id: "t1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const res = await agent.resumeSession({
      sessionId: "t1",
      cwd: "/r",
      mcpServers: [],
    } as any);
    const resumeReq = stub.requests.find((r) => r.method === "thread/resume");
    expect(resumeReq?.params).toMatchObject({ threadId: "t1" });
    expect((res.configOptions as any[]).length).toBeGreaterThan(0);
  });

  it("listSessions maps thread/list to ACP sessions", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "thread/list": {
        data: [
          { id: "t1", cwd: "/r", name: "Task 1" },
          { id: "t2", cwd: "/r2" },
        ],
      },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const res = await agent.listSessions({ cwd: "/r" } as any);
    expect(res.sessions).toEqual([
      { sessionId: "t1", cwd: "/r", title: "Task 1" },
      { sessionId: "t2", cwd: "/r2" },
    ]);
  });

  it("forkSession forks and returns a session id", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t1" } },
      "thread/fork": { thread: { id: "t2" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const res = await agent.unstable_forkSession({
      sessionId: "t1",
      cwd: "/r",
      mcpServers: [],
    } as any);
    expect(res.sessionId).toBe("t2");
  });

  it("maps a failed turn to a refusal stop reason", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "failed" } });

    expect((await done).stopReason).toBe("refusal");
  });

  it("maps an interrupted turn to cancelled", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "interrupted" } });

    expect((await done).stopReason).toBe("cancelled");
  });

  it("closeSession resolves an in-flight prompt as cancelled instead of hanging", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);

    await agent.closeSession();

    expect((await done).stopReason).toBe("cancelled");
    // The session is fully torn down: a late turn/completed is a no-op.
    stub.emit("turn/completed", { turn: { status: "completed" } });
  });

  it("reports a failed ChatGPT token refresh as the turn's cause instead of Codex's generic code", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      refreshChatgptAuthTokens: () =>
        Promise.reject(new Error("Your ChatGPT login stopped working.")),
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    await expect(
      stub.invokeRequest("account/chatgptAuthTokens/refresh", {}),
    ).rejects.toThrow("Your ChatGPT login stopped working.");
    stub.emit("error", {
      willRetry: false,
      error: { message: "auth refresh request failed: code=-32000" },
    });

    await expect(done).rejects.toThrow(
      "The agent stopped before completing this request: Your ChatGPT login stopped working.",
    );
  });

  it("rejects the prompt on a non-retried error notification", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    // willRetry:false must reject the turn rather than hang until stream close.
    stub.emit("error", { willRetry: false, error: { message: "boom" } });

    await expect(done).rejects.toThrow(
      "The agent stopped before completing this request: boom",
    );
  });

  const rejectedReasoningError = {
    willRetry: false,
    error: {
      message:
        '{"error":{"message":"The encrypted content for item rs_example could not be verified.","type":"invalid_request_error","code":"invalid_encrypted_content"}}',
    },
  };

  it.each([
    {
      scenario: "continues on a fork without reasoning items",
      fork: "succeeds",
      continuationRejected: false,
      outcome: "end_turn",
      turnStarts: 2,
      turnCompletes: ["end_turn"],
    },
    {
      scenario: "fails the turn when the fork fails",
      fork: "fails",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "fails the turn when the continuation is rejected again",
      fork: "succeeds",
      continuationRejected: true,
      outcome: "rejects",
      turnStarts: 2,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "stops when the run is cancelled during the fork",
      fork: "cancelled",
      continuationRejected: false,
      outcome: "cancelled",
      turnStarts: 1,
      turnCompletes: ["cancelled"],
    },
    {
      scenario: "stops when the run is cancelled while the fork stalls",
      fork: "stalls",
      continuationRejected: false,
      outcome: "cancelled",
      turnStarts: 1,
      turnCompletes: ["cancelled"],
    },
    {
      scenario: "fails the turn when the rollout belongs to another thread",
      fork: "foreign",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "carries a goal paused during the fork",
      fork: "goal paused",
      continuationRejected: false,
      outcome: "end_turn",
      turnStarts: 2,
      turnCompletes: ["end_turn"],
    },
    {
      scenario: "keeps a goal cleared on the fork cleared",
      fork: "goal cleared",
      continuationRejected: false,
      outcome: "end_turn",
      turnStarts: 2,
      turnCompletes: ["end_turn"],
    },
    {
      scenario: "finishes the continuation when the goal lookup hangs",
      fork: "goal lookup hangs",
      continuationRejected: false,
      outcome: "end_turn",
      turnStarts: 2,
      turnCompletes: ["end_turn"],
    },
    {
      scenario: "pauses the goal when a cancel lands during its lookup",
      fork: "goal lookup cancelled",
      continuationRejected: false,
      outcome: "cancelled",
      turnStarts: 2,
      turnCompletes: ["cancelled"],
    },
    {
      scenario: "restores the goal when a pause fails during its lookup",
      fork: "goal pause fails",
      continuationRejected: false,
      outcome: "end_turn",
      turnStarts: 2,
      turnCompletes: ["end_turn"],
    },
    {
      scenario: "keeps a goal cleared while its restore is in flight",
      fork: "goal clear races",
      continuationRejected: false,
      outcome: "cancelled",
      turnStarts: 2,
      turnCompletes: ["cancelled"],
    },
    {
      scenario: "fails the turn when the session closes during the fork",
      fork: "closed",
      continuationRejected: false,
      outcome: "cancelled",
      turnStarts: 1,
      turnCompletes: ["cancelled"],
    },
    {
      scenario: "drops an exhausted goal instead of renewing its budget",
      fork: "goal exhausted",
      continuationRejected: false,
      outcome: "end_turn",
      turnStarts: 2,
      turnCompletes: ["end_turn"],
    },
    {
      scenario: "fails the turn when a rollout line is malformed",
      fork: "malformed",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "fails the turn when a rollout record is oversized",
      fork: "oversized",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "fails the turn when the successor cannot be recorded",
      fork: "unrecorded",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "fails the turn when another session opens during the fork",
      fork: "new session",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: [],
    },
    {
      scenario: "fails the turn when compacted metadata is misaligned",
      fork: "misaligned",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "fails the turn when an MCP refresh is still in flight",
      fork: "mcp refresh",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "fails the turn when the fork never answers",
      fork: "times out",
      continuationRejected: false,
      outcome: "rejects",
      turnStarts: 1,
      turnCompletes: ["refusal"],
    },
    {
      scenario: "interrupts a continuation cancelled before turn/started",
      fork: "cancelled after start",
      continuationRejected: false,
      outcome: "cancelled",
      turnStarts: 2,
      turnCompletes: ["cancelled"],
    },
    {
      scenario: "interrupts a continuation cancelled before it started",
      fork: "cancelled at start",
      continuationRejected: false,
      outcome: "cancelled",
      turnStarts: 2,
      turnCompletes: ["cancelled"],
    },
  ])(
    "on a rejected replayed reasoning item, $scenario",
    async ({
      fork,
      continuationRejected,
      outcome,
      turnStarts,
      turnCompletes,
    }) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "codex-home-"));
      vi.stubEnv("CODEX_HOME", path.join(dir, "ambient"));
      const threadId = "0190a000-0000-7000-8000-000000000001";
      const forkId = "0190a000-0000-7000-8000-000000000002";
      const otherId = "0190a000-0000-7000-8000-000000000009";
      const sessionsDir = path.join(dir, "sessions");
      fs.mkdirSync(sessionsDir);
      if (fork === "unrecorded") {
        fs.writeFileSync(
          path.join(sessionsDir, "posthog-thread-successors"),
          "",
        );
      }
      const rolloutPath = path.join(
        sessionsDir,
        `rollout-2026-01-01T00-00-00-${threadId}.jsonl`,
      );
      const entry = (type: string, payload: Record<string, unknown>) =>
        JSON.stringify({
          timestamp: "2026-01-01T00:00:00.000Z",
          type,
          payload,
        });
      fs.writeFileSync(
        rolloutPath,
        `${[
          entry("session_meta", {
            id: fork === "foreign" ? forkId : threadId,
            session_id: threadId,
          }),
          entry("compacted", {
            message: "",
            replacement_history: [
              {
                type: "message",
                role: "user",
                content: [{ type: "input_text", text: "compacted question" }],
              },
              {
                type: "reasoning",
                id: "rs_compacted",
                summary: [],
                encrypted_content: "opaque",
              },
            ],
            replacement_history_metadata:
              fork === "misaligned"
                ? [{ source: "question" }]
                : [{ source: "question" }, { source: "thinking" }],
          }),
          entry("response_item", {
            type: "message",
            role: "user",
            content: [{ type: "input_text", text: "first question" }],
          }),
          entry("response_item", {
            type: "reasoning",
            id: "rs_example",
            summary: [],
            encrypted_content: "opaque",
          }),
          entry("response_item", {
            type: "function_call",
            name: "shell",
            call_id: "call_1",
            arguments: "{}",
          }),
          entry("response_item", {
            type: "message",
            role: "assistant",
            content: [{ type: "output_text", text: "first answer" }],
          }),
          entry("session_meta", { id: otherId, session_id: otherId }),
          ...(fork === "malformed" ? ['{"type":"response_item","pay'] : []),
          ...(fork === "oversized"
            ? [
                entry("response_item", {
                  type: "message",
                  role: "user",
                  content: [
                    { type: "input_text", text: "x".repeat(33 * 1024 * 1024) },
                  ],
                }),
              ]
            : []),
        ].join("\n")}\n`,
      );
      let forkedRollout = "";
      let turns = 0;
      let forkRequests = 0;
      let threadStarts = 0;
      let parentGoal = {
        objective: "Ship the fix",
        status: "active",
        tokenBudget: 1000,
        tokensUsed: fork === "goal exhausted" ? 1000 : 400,
      };
      let forkPath = "";
      let forkHasGoal = false;
      let clearDone = false;
      let releaseClear = () => {};
      const clearGate = new Promise<void>((resolve) => {
        releaseClear = resolve;
      });
      let agent: CodexAppServerAgent | undefined;
      let releaseRefresh = () => {};
      const refreshGate = new Promise<void>((resolve) => {
        releaseRefresh = resolve;
      });
      const stub = makeStubRpc({
        "thread/start": () =>
          ++threadStarts === 1
            ? { thread: { id: threadId, path: rolloutPath } }
            : { thread: { id: otherId } },
        "thread/resume": async (params: { threadId: string }) => {
          await refreshGate;
          return { thread: { id: params.threadId } };
        },
        "thread/goal/get": async (params: { threadId: string }) => {
          if (fork === "goal lookup hangs") return new Promise(() => {});
          if (fork === "goal lookup cancelled") {
            await agent?.cancel({ sessionId: threadId });
          }
          if (fork === "goal clear races" && params.threadId === threadId) {
            void agent?.prompt({
              sessionId: threadId,
              prompt: [{ type: "text", text: "/goal clear" }],
            } as unknown as PromptRequest);
            setTimeout(releaseClear, 20);
          }
          if (fork === "goal pause fails" && params.threadId === threadId) {
            await agent
              ?.prompt({
                sessionId: threadId,
                prompt: [{ type: "text", text: "/goal pause" }],
              } as unknown as PromptRequest)
              .catch(() => undefined);
          }
          return { goal: params.threadId === threadId ? parentGoal : null };
        },
        "thread/goal/clear": async () => {
          if (fork === "goal clear races") await clearGate;
          clearDone = true;
          return { cleared: false };
        },
        "thread/goal/set": (params: {
          threadId: string;
          objective?: string;
        }) => {
          if (params.threadId === forkId && params.objective) {
            forkHasGoal = true;
          }
          if (params.threadId === forkId && !forkHasGoal) {
            throw new Error("goal not found");
          }
          if (params.threadId === threadId) {
            parentGoal = { ...parentGoal, ...params };
          }
          return { goal: { ...parentGoal, ...params } };
        },
        "turn/start": async () => {
          const id = `turn_${++turns}`;
          if (fork === "goal cleared" && turns === 2) {
            await agent?.prompt({
              sessionId: threadId,
              prompt: [{ type: "text", text: "/goal clear" }],
            } as unknown as PromptRequest);
          }
          if (fork === "cancelled at start" && turns === 2) {
            await agent?.cancel({ sessionId: threadId });
          }
          return { turn: { id } };
        },
        "thread/fork": async (params: { path: string }) => {
          forkRequests++;
          forkPath = params.path;
          if (fork === "fails") {
            throw Object.assign(new Error("fork failed: sk-example"), {
              code: -32603,
            });
          }
          forkedRollout = fs.readFileSync(params.path, "utf8");
          if (fork === "new session") {
            await agent?.newSession({
              cwd: "/r",
            } as unknown as NewSessionRequest);
          }
          if (fork === "goal paused") {
            await agent?.prompt({
              sessionId: threadId,
              prompt: [{ type: "text", text: "/goal pause" }],
            } as unknown as PromptRequest);
          }
          if (fork === "cancelled" || fork === "stalls") {
            await agent?.cancel({ sessionId: threadId });
          }
          if (fork === "closed") await agent?.closeSession();
          if (fork === "stalls") return new Promise(() => {});
          if (fork === "times out") {
            vi.advanceTimersByTime(600_000);
            return new Promise(() => {});
          }
          const forkRollout = path.join(
            sessionsDir,
            `rollout-2026-01-01T00-00-01-${forkId}.jsonl`,
          );
          fs.writeFileSync(forkRollout, "");
          return { thread: { id: forkId, path: forkRollout } };
        },
      });
      const { client, extNotifications } = makeFakeClient();
      agent = new CodexAppServerAgent(client, {
        processOptions: { binaryPath: "/x/codex", codexHome: dir },
        rpcFactory: stub.factory,
      });

      const warn = vi.spyOn(agent.logger, "warn");
      await agent.newSession({
        cwd: "/r",
        _meta: { taskRunId: "run_1" },
      } as unknown as NewSessionRequest);
      const refresh =
        fork === "mcp refresh"
          ? agent.extMethod("_posthog/refresh_session", { mcpServers: [] })
          : undefined;
      const done = agent.prompt({
        sessionId: threadId,
        prompt: [{ type: "text", text: "second question" }],
      } as unknown as PromptRequest);
      await vi.waitFor(() => expect(turns).toBe(1));
      if (fork === "times out") {
        vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
        onTestFinished(() => {
          vi.useRealTimers();
        });
      }
      stub.emit("error", rejectedReasoningError);
      if (fork === "cancelled after start") {
        await vi.waitFor(() => expect(turns).toBe(2));
        await new Promise((resolve) => setImmediate(resolve));
        await agent.cancel({ sessionId: threadId });
      }
      if (
        [
          "succeeds",
          "goal paused",
          "goal cleared",
          "goal exhausted",
          "goal lookup hangs",
          "goal pause fails",
        ].includes(fork)
      ) {
        await vi.waitFor(() => expect(turns).toBe(2));
        await new Promise((resolve) => setImmediate(resolve));
        if (continuationRejected) {
          stub.emit("error", rejectedReasoningError);
        } else {
          stub.emit("turn/completed", {
            turn: { id: "turn_2", status: "completed" },
          });
        }
      }

      if (outcome === "rejects") {
        await expect(done).rejects.toThrow("could not be verified");
      } else {
        await expect(done).resolves.toMatchObject({ stopReason: outcome });
      }
      releaseRefresh();
      await refresh;
      expect(turns).toBe(turnStarts);
      expect(forkRequests).toBe(
        [
          "foreign",
          "misaligned",
          "malformed",
          "oversized",
          "mcp refresh",
        ].includes(fork)
          ? 0
          : 1,
      );
      if (fork === "cancelled at start" || fork === "cancelled after start") {
        expect(
          stub.requests.filter((r) => r.method === "turn/interrupt").at(-1)
            ?.params,
        ).toMatchObject({ turnId: "turn_2" });
        const interruptsOfTurn2 = () =>
          stub.requests.filter(
            (r) =>
              r.method === "turn/interrupt" &&
              (r.params as { turnId?: string }).turnId === "turn_2",
          ).length;
        const sentBeforeStart = interruptsOfTurn2();
        stub.emit("turn/started", { threadId: forkId, turn: { id: "turn_2" } });
        expect(interruptsOfTurn2()).toBe(sentBeforeStart + 1);
        expect(
          extNotifications.some(
            (n) => n.method === "_posthog/background_turn_started",
          ),
        ).toBe(false);
      }
      if (fork === "new session") {
        expect(
          fs.existsSync(
            path.join(sessionsDir, "posthog-thread-successors", otherId),
          ),
        ).toBe(false);
      }
      if (fork === "closed") {
        expect(
          fs.existsSync(
            path.join(sessionsDir, "posthog-thread-successors", threadId),
          ),
        ).toBe(false);
      }
      const forkGoalSets = stub.requests
        .filter(
          (r) =>
            r.method === "thread/goal/set" &&
            (r.params as { threadId?: string }).threadId === forkId,
        )
        .map((r) => r.params);
      if (fork === "goal paused") {
        expect(forkGoalSets).toEqual([
          expect.objectContaining({ status: "paused", tokenBudget: 600 }),
        ]);
      }
      if (fork === "goal cleared" || fork === "goal lookup hangs") {
        expect(forkGoalSets).toEqual([]);
      }
      if (fork === "goal lookup cancelled") {
        await vi.waitFor(() =>
          expect(
            stub.requests.filter(
              (r) =>
                r.method === "thread/goal/set" &&
                (r.params as { threadId?: string }).threadId === forkId,
            ),
          ).toEqual([
            expect.objectContaining({
              params: expect.objectContaining({ status: "paused" }),
            }),
          ]),
        );
      }
      if (fork === "goal clear races") {
        await vi.waitFor(() => expect(clearDone).toBe(true));
        await new Promise((resolve) => setImmediate(resolve));
        expect(
          stub.requests.filter(
            (r) =>
              r.method === "thread/goal/set" &&
              (r.params as { threadId?: string }).threadId === forkId,
          ),
        ).toEqual([]);
      }
      if (fork === "goal pause fails") {
        await vi.waitFor(() =>
          expect(
            stub.requests.filter(
              (r) =>
                r.method === "thread/goal/set" &&
                (r.params as { objective?: string }).objective ===
                  "Ship the fix",
            ),
          ).toEqual([
            expect.objectContaining({
              params: expect.objectContaining({ threadId: forkId }),
            }),
          ]),
        );
      }
      const goalStates = () =>
        extNotifications
          .filter((n) => n.method === "_posthog/codex_goal")
          .map((n) => (n.params as { goal: unknown }).goal);
      if (fork === "goal exhausted") {
        await vi.waitFor(() => expect(goalStates()).toEqual([null]));
        expect(forkGoalSets).toEqual([]);
      }
      if (fork === "succeeds") {
        await vi.waitFor(() =>
          expect(goalStates()).toEqual([
            expect.objectContaining({
              objective: "Ship the fix",
              status: "active",
              tokenBudget: 600,
            }),
          ]),
        );
      }
      if (fork === "succeeds" || fork === "fails") {
        expect(fs.existsSync(forkPath)).toBe(fork === "succeeds");
      }
      expect(JSON.stringify(warn.mock.calls)).not.toContain("sk-example");
      const deletes = () =>
        stub.requests
          .filter((r) => r.method === "thread/delete")
          .map((r) => r.params);
      if (["cancelled", "closed", "unrecorded", "new session"].includes(fork)) {
        const copyId = path.basename(forkPath).slice(-42, -6);
        await vi.waitFor(() =>
          expect(deletes()).toEqual([
            { threadId: forkId },
            { threadId: copyId },
          ]),
        );
      }
      if (fork === "succeeds") expect(deletes()).toEqual([]);
      expect(
        extNotifications
          .filter((n) => n.method === "_posthog/turn_complete")
          .map((n) => (n.params as { stopReason: string }).stopReason),
      ).toEqual(turnCompletes);
      if (fork === "succeeds") {
        expect(forkedRollout).toContain("compacted question");
        expect(forkedRollout).toContain("first answer");
        expect(forkedRollout).toContain(otherId);
        expect(forkedRollout).toContain("call_1");
        expect(forkedRollout).not.toMatch(/rs_example|rs_compacted/);
        expect(forkedRollout).toContain(
          '"replacement_history_metadata":[{"source":"question"}]',
        );
        expect(
          stub.requests.filter((r) => r.method === "turn/start").at(-1)?.params,
        ).toMatchObject({ threadId: forkId });
        expect(
          stub.requests.find((r) => r.method === "thread/fork")?.params,
        ).toMatchObject({ excludeTurns: true });
        const goalSet = stub.requests.findIndex(
          (r) => r.method === "thread/goal/set",
        );
        expect(stub.requests[goalSet]?.params).toEqual({
          threadId: forkId,
          objective: "Ship the fix",
          status: "active",
          tokenBudget: 600,
        });
        expect(goalSet).toBeGreaterThan(
          stub.requests.findLastIndex((r) => r.method === "turn/start"),
        );

        for (const name of fs.readdirSync(dir)) {
          if (name !== "sessions")
            fs.rmSync(path.join(dir, name), { recursive: true });
        }
        const resumed = new CodexAppServerAgent(makeFakeClient().client, {
          processOptions: { binaryPath: "/x/codex", codexHome: dir },
          rpcFactory: stub.factory,
        });
        await resumed.resumeSession({
          sessionId: threadId,
          cwd: "/r",
        } as unknown as ResumeSessionRequest);
        expect(
          stub.requests.filter((r) => r.method === "thread/resume").at(-1)
            ?.params,
        ).toMatchObject({ threadId: forkId });
      }
    },
  );

  it("renders a non-retried policy error as agent output", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1", status: "inProgress" } },
    });
    const sessionUpdates: unknown[] = [];
    const messageDelivery = new Promise<void>(() => {});
    const client = {
      sessionUpdate: async (notification: unknown) => {
        sessionUpdates.push(notification);
        await messageDelivery;
      },
      requestPermission: async () => ({
        outcome: "selected" as const,
        optionId: "allow",
      }),
      extNotification: async () => {},
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("error", {
      willRetry: false,
      error: {
        message: "This content was flagged for possible cybersecurity risk.",
        codexErrorInfo: "cyberPolicy",
      },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "failed" },
    });

    expect((await done).stopReason).toBe("refusal");
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: {
          type: "text",
          text: "This request was blocked because it may pose a cybersecurity risk. Revise the request and try again.",
        },
      },
    });
  });

  it("renders a gateway usage policy error as agent output", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("error", {
      willRetry: false,
      error: {
        message:
          "Invalid prompt: your prompt was flagged as potentially violating our usage policy.",
        codexErrorInfo: "other",
      },
    });

    expect((await done).stopReason).toBe("refusal");
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: {
          type: "text",
          text: "This request was blocked by a safety policy. Revise the request and try again.",
        },
      },
    });
  });

  it("renders ChatGPT's own usage-limit message instead of the generic fallback", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("error", {
      willRetry: false,
      error: {
        message:
          "You've hit your usage limit. To continue using Codex and get access to GPT-5.3-Codex, start a free trial of Plus today (https://chatgpt.com/explore/plus), or try again at Oct 2nd, 2026 9:53 AM.",
        codexErrorInfo: "usageLimitExceeded",
      },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "failed" },
    });

    expect((await done).stopReason).toBe("refusal");
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: {
          type: "text",
          text: "You've hit your usage limit. To continue using Codex and get access to GPT-5.3-Codex, start a free trial of Plus today (https://chatgpt.com/explore/plus), or try again at Oct 2nd, 2026 9:53 AM.",
        },
      },
    });
  });

  it("renders a policy error after the turn already completed", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1", status: "inProgress" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", {
      turn: { status: "failed" },
    });
    stub.emit("error", {
      willRetry: false,
      error: {
        message: "This content was flagged for possible cybersecurity risk.",
        codexErrorInfo: "cyberPolicy",
      },
    });

    await vi.waitFor(() => {
      expect(sessionUpdates).toContainEqual({
        sessionId: "t",
        update: {
          sessionUpdate: "agent_message_chunk",
          content: {
            type: "text",
            text: "This request was blocked because it may pose a cybersecurity risk. Revise the request and try again.",
          },
        },
      });
    });
    await expect(done).resolves.toMatchObject({ stopReason: "refusal" });
  });

  it("ignores a policy error from a failed previous turn", async () => {
    vi.useFakeTimers();
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1", status: "inProgress" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "first" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "failed" },
    });
    await vi.advanceTimersByTimeAsync(250);
    await expect(first).resolves.toMatchObject({ stopReason: "refusal" });

    const second = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "second" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "turn_2" } });
    stub.emit("error", {
      turnId: "turn_1",
      willRetry: false,
      error: {
        message: "This content was flagged for possible cybersecurity risk.",
        codexErrorInfo: "cyberPolicy",
      },
    });

    expect(sessionUpdates).not.toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: {
          type: "text",
          text: "This request was blocked because it may pose a cybersecurity risk. Revise the request and try again.",
        },
      },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    await expect(second).resolves.toMatchObject({ stopReason: "end_turn" });
    vi.useRealTimers();
  });

  it("settles a failed completion when Codex omits turn/started", async () => {
    vi.useFakeTimers();
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "failed" },
    });

    await vi.advanceTimersByTimeAsync(250);
    await expect(done).resolves.toMatchObject({ stopReason: "refusal" });
    vi.useRealTimers();
  });

  it("keeps the retried cause when the retries run out", async () => {
    vi.useFakeTimers();
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    const rejection = expect(done).rejects.toMatchObject({
      data: expect.objectContaining({
        classification: "upstream_provider_failure",
        result: "API Error: 503",
      }),
    });
    stub.emit("turn/started", { turn: { id: "turn_1" } });
    // A retried error carries the only text; turn/completed has none of its own.
    stub.emit("error", {
      turnId: "turn_1",
      willRetry: true,
      error: { message: "API Error: 503 Service Unavailable" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "failed" },
    });

    await vi.advanceTimersByTimeAsync(250);
    await rejection;
    expect(sessionUpdates).not.toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          update: expect.objectContaining({
            sessionUpdate: "agent_message_chunk",
          }),
        }),
      ]),
    );
    vi.useRealTimers();
  });

  it("surfaces the completion's own fatal cause when it is the only one", async () => {
    vi.useFakeTimers();
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    const rejection = expect(done).rejects.toMatchObject({
      data: expect.objectContaining({
        classification: "upstream_provider_failure",
        result: "API Error: 502",
      }),
    });
    stub.emit("turn/started", { turn: { id: "turn_1" } });
    // codex reports the cause only on the completion — no error notification arrived.
    stub.emit("turn/completed", {
      turn: {
        id: "turn_1",
        status: "failed",
        error: { message: "API Error: 502 Bad Gateway" },
      },
    });

    await vi.advanceTimersByTimeAsync(250);
    await rejection;
    expect(sessionUpdates).not.toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          update: expect.objectContaining({
            sessionUpdate: "agent_message_chunk",
          }),
        }),
      ]),
    );
    vi.useRealTimers();
  });

  it("prefers the completion's terminal cause over a stale retry message", async () => {
    vi.useFakeTimers();
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    const rejection = expect(done).rejects.toMatchObject({
      data: expect.objectContaining({
        classification: "upstream_provider_failure",
        result: "API Error: 500",
      }),
    });
    stub.emit("turn/started", { turn: { id: "turn_1" } });
    // A retry reports one cause; the turn then dies for a different terminal reason.
    stub.emit("error", {
      turnId: "turn_1",
      willRetry: true,
      error: { message: "API Error: 503 Service Unavailable" },
    });
    stub.emit("turn/completed", {
      turn: {
        id: "turn_1",
        status: "failed",
        error: { message: "API Error: 500 Internal Server Error" },
      },
    });

    await vi.advanceTimersByTimeAsync(250);
    await rejection;
    expect(sessionUpdates).not.toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          update: expect.objectContaining({
            sessionUpdate: "agent_message_chunk",
          }),
        }),
      ]),
    );
    vi.useRealTimers();
  });

  it("does not attribute a pre-steer retry cause to a steered turn", async () => {
    vi.useFakeTimers();
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "turn_1" } });
    // turn_1 hits a transient provider error that codex will retry.
    stub.emit("error", {
      turnId: "turn_1",
      willRetry: true,
      error: { message: "API Error: 503 Service Unavailable" },
    });
    // A steer rotates the active turn id to turn_2 (the continuation turn).
    stub.emit("turn/started", { turn: { id: "turn_2" } });
    // turn_2 then fails through a bare completion with no cause of its own.
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "failed" },
    });

    await vi.advanceTimersByTimeAsync(250);
    await expect(done).resolves.toMatchObject({ stopReason: "refusal" });
    // turn_1's transient cause must not be reported as turn_2's failure.
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: {
          type: "text",
          text: "The agent stopped before completing this request. Please try again.",
        },
      },
    });
    expect(sessionUpdates).not.toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: {
          type: "text",
          text: "The agent stopped before completing this request: API Error: 503 Service Unavailable",
        },
      },
    });
    vi.useRealTimers();
  });

  it("does not let an ID-less failed completion refuse a later prompt", async () => {
    vi.useFakeTimers();
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "first" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", {
      turn: { status: "failed" },
    });
    stub.emit("error", { willRetry: false, error: { message: "boom" } });
    await expect(first).rejects.toThrow(
      "The agent stopped before completing this request: boom",
    );

    const second = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "second" }],
    } as unknown as PromptRequest);
    await vi.advanceTimersByTimeAsync(250);
    stub.emit("turn/completed", {
      turn: { status: "completed" },
    });

    await expect(second).resolves.toMatchObject({ stopReason: "end_turn" });
    vi.useRealTimers();
  });

  it("rejects a malformed fatal error payload", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("error", { willRetry: false, error: { message: {} } });

    await expect(done).rejects.toThrow(
      "The agent stopped before completing this request. Please try again.",
    );
  });

  it.each([
    {
      cause: "unexpected status 503 Service Unavailable: retry",
      classification: "upstream_provider_failure",
      sanitized: "unexpected status 503",
      retryAfterMs: undefined,
    },
    {
      cause: `Rate limit exceeded: ${"x".repeat(400)} Please try again in 12.3s.`,
      classification: "upstream_rate_limited",
      sanitized: "upstream_rate_limited",
      retryAfterMs: 12_300,
    },
  ])(
    "carries the app-server cause and $classification on a fatal error",
    async ({ cause, classification, sanitized, retryAfterMs }) => {
      // The display carries the app-server's cause, and the error data carries its
      // classification so the host can tell a transient upstream cut from a real
      // agent error. Without the classification the host skips its bounded turn
      // retry and the run dies.
      const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
      const { client, extNotifications } = makeFakeClient();
      const agent = new CodexAppServerAgent(client, {
        processOptions: { binaryPath: "/x/codex" },
        rpcFactory: stub.factory,
      });

      await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
      const done = agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "go" }],
      } as unknown as PromptRequest);
      stub.emit("thread/tokenUsage/updated", {
        tokenUsage: {
          total: { inputTokens: 10, outputTokens: 5 },
          last: { inputTokens: 10, outputTokens: 5 },
        },
      });
      stub.emit("item/completed", {
        item: { type: "fileChange", id: "edit-1", changes: [] },
      });
      stub.emit("error", {
        willRetry: false,
        error: { message: cause },
      });

      const err = await done.then(
        () => {
          throw new Error("prompt resolved instead of rejecting");
        },
        (e: unknown) => e,
      );
      expect(err).toBeInstanceOf(RequestError);
      // Exact match: the client renders this sentence, so a stray "Internal
      // error: " prefix from RequestError.internalError() would be a regression a
      // substring assertion could not catch.
      expect((err as RequestError).message).toBe(
        `The agent stopped before completing this request: ${cause.length > 400 ? `${cause.slice(0, 400)}...` : cause}`,
      );
      expect((err as RequestError).data).toMatchObject({
        classification,
        result: sanitized,
        madeProgress: true,
        usage: {
          inputTokens: 10,
          outputTokens: 5,
          totalTokens: 15,
        },
      });
      expect(
        ((err as RequestError).data as { retryAfterMs?: number }).retryAfterMs,
      ).toBe(retryAfterMs);
      expect(
        extNotifications.filter(
          (notification) => notification.method === "_posthog/turn_complete",
        ),
      ).toHaveLength(0);
    },
  );

  it("rejects the prompt when the fatal error is a gateway billing denial", async () => {
    // A silent refusal would hide the free-tier gate: the host only shows the
    // upgrade modal when the prompt rejects with the gateway's message.
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("error", {
      willRetry: false,
      error: {
        message:
          "unexpected status 403 Forbidden: Model 'gpt-5.5' needs a paid PostHog plan. Models available on the free tier: @cf/zai-org/glm-5.2. (rate_limit)",
      },
    });

    const err = await done.then(
      () => {
        throw new Error("prompt resolved instead of rejecting");
      },
      (e: unknown) => e,
    );
    // Must be a RequestError with the gateway text in its message — a plain
    // Error crosses the ACP boundary as a bare "Internal error", which the
    // host classifies as fatal and answers with a kill/respawn loop.
    expect(err).toBeInstanceOf(RequestError);
    expect((err as RequestError).message).toContain("Internal error: ");
    expect((err as RequestError).message).toContain(
      "needs a paid PostHog plan",
    );
  });

  it("rejects the prompt with guidance when the gateway request is too large", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "continue" }],
    } as unknown as PromptRequest);
    stub.emit("error", {
      willRetry: false,
      error: {
        message:
          "unexpected status 413 Payload Too Large: Request body too large",
      },
    });

    await expect(done).rejects.toThrow(
      "This conversation is too large to continue",
    );
  });

  it("ends the turn without turn/start when no prompt block is usable", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const res = await agent.prompt({
      sessionId: "t",
      prompt: [{ type: "audio", data: "AAAA", mimeType: "audio/wav" }],
    } as unknown as PromptRequest);

    expect(res.stopReason).toBe("end_turn");
    expect(stub.requests.some((r) => r.method === "turn/start")).toBe(false);
  });

  it("settles a turn once when error and turn/completed both arrive", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const outputs: Array<Record<string, unknown>> = [];
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
      onStructuredOutput: async (o) => {
        outputs.push(o);
      },
    });
    const schema = {
      type: "object",
      properties: { ok: { type: "boolean" } },
      required: ["ok"],
    };

    await agent.newSession({
      cwd: "/r",
      _meta: { jsonSchema: schema, taskRunId: "run_x" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);

    stub.emit("item/completed", {
      item: { type: "agentMessage", id: "a1", text: '{"ok":true}' },
    });
    // error + turn/completed for one turn must settle the prompt and idle signal once.
    stub.emit("error", { willRetry: false, error: { message: "boom" } });
    stub.emit("turn/completed", { turn: { status: "failed" } });
    await expect(done).rejects.toThrow(
      "The agent stopped before completing this request: boom",
    );

    // Structured output is gated on a clean end_turn: a failed turn records nothing.
    expect(outputs).toEqual([]);
    expect(
      extNotifications.filter((n) => n.method === "_posthog/turn_complete")
        .length,
    ).toBe(1);
  });

  it("routes command approvals to the host and maps allow to a decision envelope", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const decision = await stub.invokeRequest(
      "item/commandExecution/requestApproval",
      { itemId: "i", command: "ls -la" },
    );

    expect(decision).toEqual({ decision: "accept" });
  });

  it("rejects the pending turn when the app-server stream closes", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "hi" }],
    } as unknown as PromptRequest);

    stub.triggerClose();

    await expect(done).rejects.toThrow(/exited before the turn completed/);
  });

  it("interrupts by sending turn/interrupt with the live threadId + turnId", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    // turn/started carries the live turnId the server REQUIRES on turn/interrupt (else -32600).
    stub.emit("turn/started", { turn: { id: "turn_1" } });

    await agent.cancel({ sessionId: "t" });

    expect((await done).stopReason).toBe("cancelled");
    const req = stub.requests.find((r) => r.method === "turn/interrupt");
    expect(req?.params).toEqual({ threadId: "t", turnId: "turn_1" });
  });

  it("a cancelled turn's late completion does not cancel the follow-up turn", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

    // Turn 1, then cancel it (records turn_1 as interrupted).
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "turn_1" } });
    await agent.cancel({ sessionId: "t" });
    expect((await first).stopReason).toBe("cancelled");

    // Follow-up turn 2.
    const second = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "again" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "turn_2" } });
    // The cancelled turn's late completion arrives during turn 2 — it must be ignored.
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "interrupted" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    expect((await second).stopReason).toBe("end_turn");
  });

  it("emits _posthog/turn_complete with cancelled on interrupt (matches codex-acp)", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/r",
      _meta: { taskRunId: "run_c" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    // Emit turn/started so the interrupt actually reaches the binary (else false-green on local finalize).
    stub.emit("turn/started", { turn: { id: "turn_1" } });
    await agent.cancel({ sessionId: "t" });

    expect((await done).stopReason).toBe("cancelled");
    // The interrupt RPC was genuinely sent (not just locally finalized)...
    expect(
      stub.requests.find((r) => r.method === "turn/interrupt")?.params,
    ).toEqual({ threadId: "t", turnId: "turn_1" });
    // ...and a cancelled turn still emits the cloud idle signal, exactly once.
    const tcs = extNotifications.filter(
      (n) => n.method === "_posthog/turn_complete",
    );
    expect(tcs).toHaveLength(1);
    expect((tcs[0].params as { stopReason?: string }).stopReason).toBe(
      "cancelled",
    );
  });

  it("skips turn/interrupt (but still finalizes cancelled) when no turn/started arrived", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    // No turn/started → no turnId: interrupt() must skip the RPC (else -32600) and still finalize.
    await agent.cancel({ sessionId: "t" });

    expect((await done).stopReason).toBe("cancelled");
    expect(stub.requests.some((r) => r.method === "turn/interrupt")).toBe(
      false,
    );
  });

  it("rejects a concurrent prompt while a turn is in progress", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);

    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "again" }],
      } as unknown as PromptRequest),
    ).rejects.toThrow(/already in progress/);

    stub.emit("turn/completed", { turn: { status: "completed" } });
    await first;
  });

  it("runs sequential turns on the same session", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "one" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    expect((await first).stopReason).toBe("end_turn");

    const second = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "two" }],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    expect((await second).stopReason).toBe("end_turn");
  });

  it("maps a rejected approval to decline", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient({
      outcome: "selected",
      optionId: "reject",
    });
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    expect(
      await stub.invokeRequest("item/fileChange/requestApproval", {
        itemId: "i",
      }),
    ).toEqual({ decision: "decline" });
  });

  it("maps a cancelled approval to cancel", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient({ outcome: "cancelled" });
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    expect(
      await stub.invokeRequest("item/commandExecution/requestApproval", {
        itemId: "i",
        command: "ls",
      }),
    ).toEqual({ decision: "cancel" });
  });

  it("folds a mid-turn prompt into the running turn via turn/steer", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "one" }],
    } as unknown as PromptRequest);

    // The active turn id arrives via turn/started; it's the steer precondition.
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });

    const second = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "more context" }],
    } as unknown as PromptRequest);

    await expect(second).resolves.toMatchObject({
      stopReason: "end_turn",
      _meta: { steer: true },
    });

    // The original prompt remains the sole owner of turn completion.
    stub.emit("thread/tokenUsage/updated", {
      tokenUsage: {
        last: {
          totalTokens: 45,
          inputTokens: 30,
          cachedInputTokens: 5,
          outputTokens: 10,
        },
      },
    });
    stub.emit("turn/completed", { turn: { status: "completed" } });
    const firstResult = await first;
    expect(firstResult).toMatchObject({
      stopReason: "end_turn",
      usage: { totalTokens: 45 },
    });

    const steer = stub.requests.find((r) => r.method === "turn/steer");
    expect(steer?.params).toMatchObject({
      threadId: "t",
      expectedTurnId: "turn_1",
      input: [{ type: "text", text: "more context" }],
    });
    // Only one turn/start — the second prompt steered rather than starting anew.
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
  });

  it("interrupts the running turn and continues it with the steered message", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "write a long poem" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });

    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "stop, do this instead" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({
      stopReason: "end_turn",
      _meta: { steer: true },
    });

    expect(
      stub.requests.find((r) => r.method === "turn/interrupt")?.params,
    ).toMatchObject({ threadId: "t", turnId: "turn_1" });
    const starts = stub.requests.filter((r) => r.method === "turn/start");
    expect(starts).toHaveLength(2);
    expect(starts[1].params).toMatchObject({
      input: [{ type: "text", text: "stop, do this instead" }],
    });
    expect(stub.requests.some((r) => r.method === "turn/steer")).toBe(false);
    expect(sessionUpdates).toContainEqual(
      expect.objectContaining({
        update: expect.objectContaining({
          sessionUpdate: "user_message_chunk",
          content: { type: "text", text: "stop, do this instead" },
        }),
      }),
    );

    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "interrupted" },
    });
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_2" } });
    await Promise.race([
      first.then(() => "settled"),
      new Promise((r) => setTimeout(() => r("pending"), 10)),
    ]).then((state) => expect(state).toBe("pending"));

    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    await expect(first).resolves.toMatchObject({ stopReason: "end_turn" });
  });

  it("interrupts the continuation when a cancel wins the race to start it", async () => {
    let starts = 0;
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": () => {
        starts += 1;
        return { turn: { id: `turn_${starts}` } };
      },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "write a long poem" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });

    const steer = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "do this instead" }],
      _meta: { steer: true },
    } as unknown as PromptRequest);
    await agent.cancel({ sessionId: "t" } as unknown as CancelNotification);
    await expect(first).resolves.toMatchObject({ stopReason: "cancelled" });
    await expect(steer).resolves.toMatchObject({
      _meta: { steer: false, steerDeclineCause: "cancelled" },
    });

    const interrupted = stub.requests
      .filter((r) => r.method === "turn/interrupt")
      .map((r) => (r.params as { turnId?: string }).turnId);
    expect(interrupted).toContain("turn_2");
  });

  it("declines a steer that arrives while a cancel is still interrupting", async () => {
    let starts = 0;
    let releaseInterrupt: (() => void) | undefined;
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": () => {
        starts += 1;
        return { turn: { id: `turn_${starts}` } };
      },
      "turn/interrupt": () =>
        new Promise((resolve) => {
          releaseInterrupt = () => resolve({});
        }),
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "write a long poem" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });

    const cancelling = agent.cancel({
      sessionId: "t",
    } as unknown as CancelNotification);
    await vi.waitFor(() => expect(releaseInterrupt).toBeDefined());

    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "do this instead" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({
      _meta: { steer: false, steerDeclineCause: "cancelled" },
    });
    expect(starts).toBe(1);

    releaseInterrupt?.();
    await cancelling;
    await expect(first).resolves.toMatchObject({ stopReason: "cancelled" });
  });

  it("interrupts a steered turn cancelled before turn/started", async () => {
    let starts = 0;
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": () => ({ turn: { id: `turn_${++starts}` } }),
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "write a long poem" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });
    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "do this instead" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({ _meta: { steer: true } });

    await agent.cancel({ sessionId: "t" } as unknown as CancelNotification);

    expect(
      stub.requests.filter((r) => r.method === "turn/interrupt").at(-1)?.params,
    ).toMatchObject({ turnId: "turn_2" });
    await expect(first).resolves.toMatchObject({ stopReason: "cancelled" });
  });

  it("declines a second steer that overlaps the first's interrupt window", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "write a long poem" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });

    const steerA = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "do A instead" }],
      _meta: { steer: true },
    } as unknown as PromptRequest);
    const steerB = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "do B instead" }],
      _meta: { steer: true },
    } as unknown as PromptRequest);

    await expect(steerA).resolves.toMatchObject({ _meta: { steer: true } });
    await expect(steerB).resolves.toMatchObject({
      _meta: { steer: false, steerDeclineCause: "steer_in_flight" },
    });
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      2,
    );

    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "interrupted" },
    });
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_2" } });
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    await expect(first).resolves.toMatchObject({ stopReason: "end_turn" });
  });

  it("sums both native turns' usage when a steer splits the host turn", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "write a long poem" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });
    stub.emit(
      "thread/tokenUsage/updated",
      tokenUsage({
        inputTokens: 400,
        cachedInputTokens: 50,
        outputTokens: 80,
        reasoningOutputTokens: 20,
        totalTokens: 500,
      }),
    );

    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "stop, do this instead" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({ _meta: { steer: true } });

    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "interrupted" },
    });
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_2" } });
    stub.emit(
      "thread/tokenUsage/updated",
      tokenUsage({
        inputTokens: 100,
        cachedInputTokens: 10,
        outputTokens: 20,
        reasoningOutputTokens: 5,
        totalTokens: 130,
      }),
    );
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });

    await expect(first).resolves.toMatchObject({
      stopReason: "end_turn",
      usage: {
        inputTokens: 500,
        outputTokens: 100,
        cachedReadTokens: 60,
        thoughtTokens: 25,
        totalTokens: 630,
      },
    });
  });

  it("still delivers the steer when the interrupt loses the race to the turn's end", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
      "turn/interrupt": new AppServerRequestError(
        -32600,
        "no active turn to interrupt",
      ),
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "one" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });

    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "steer me" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({ _meta: { steer: true } });
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      2,
    );

    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_2" } });
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    await expect(first).resolves.toMatchObject({ stopReason: "end_turn" });
  });

  it("declines a steer whose continuation turn cannot start, and ends the turn", async () => {
    let starts = 0;
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": () => {
        starts += 1;
        if (starts > 1) throw new Error("turn/start transport failed");
        return { turn: { id: "turn_1" } };
      },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "one" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });

    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "lost steer" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({
      _meta: { steer: false, steerDeclineCause: "continuation_failed" },
    });
    expect(sessionUpdates).not.toContainEqual(
      expect.objectContaining({
        update: expect.objectContaining({
          sessionUpdate: "user_message_chunk",
          content: { type: "text", text: "lost steer" },
        }),
      }),
    );

    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "interrupted" },
    });
    await expect(first).resolves.toMatchObject({ stopReason: "cancelled" });
  });

  it("does not double-count usage when a failed steer leaves the original turn running", async () => {
    let starts = 0;
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": () => {
        starts += 1;
        if (starts > 1) throw new Error("turn/start transport failed");
        return { turn: { id: "turn_1" } };
      },
      "turn/interrupt": new AppServerRequestError(
        -32600,
        "no active turn to interrupt",
      ),
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "one" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { threadId: "t", turn: { id: "turn_1" } });
    stub.emit(
      "thread/tokenUsage/updated",
      tokenUsage({
        inputTokens: 400,
        cachedInputTokens: 50,
        outputTokens: 80,
        reasoningOutputTokens: 20,
        totalTokens: 500,
      }),
    );

    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "lost steer" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({ _meta: { steer: false } });

    stub.emit(
      "thread/tokenUsage/updated",
      tokenUsage({
        inputTokens: 600,
        cachedInputTokens: 70,
        outputTokens: 120,
        reasoningOutputTokens: 30,
        totalTokens: 750,
      }),
    );
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });

    await expect(first).resolves.toMatchObject({
      stopReason: "end_turn",
      usage: {
        inputTokens: 600,
        outputTokens: 120,
        cachedReadTokens: 70,
        thoughtTokens: 30,
        totalTokens: 750,
      },
    });
  });

  it("declines an explicit steer after the active turn has ended", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    await expect(
      agent.prompt({
        sessionId: "t",
        prompt: [{ type: "text", text: "too late" }],
        _meta: { steer: true },
      } as unknown as PromptRequest),
    ).resolves.toMatchObject({
      _meta: { steer: false, steerDeclineCause: "no_in_flight_turn" },
    });
    expect(
      stub.requests.filter((request) => request.method === "turn/start"),
    ).toHaveLength(0);
    expect(sessionUpdates).not.toContainEqual(
      expect.objectContaining({
        update: expect.objectContaining({
          sessionUpdate: "user_message_chunk",
          content: { type: "text", text: "too late" },
        }),
      }),
    );
  });

  it("refreshes the live turnId from each turn/steer response", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
      "turn/steer": { turnId: "turn_2" }, // the server rotates the active turn id
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const first = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "one" }],
    } as unknown as PromptRequest);
    stub.emit("turn/started", { turn: { id: "turn_1" } });

    const second = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "two" }],
    } as unknown as PromptRequest);
    // Let the first steer's rotated turnId apply before the next steer reads it.
    await new Promise((r) => setTimeout(r, 0));
    const third = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "three" }],
    } as unknown as PromptRequest);

    stub.emit("turn/completed", { turn: { status: "completed" } });
    await Promise.all([first, second, third]);

    const steers = stub.requests.filter((r) => r.method === "turn/steer");
    expect(steers).toHaveLength(2);
    expect(
      (steers[0].params as { expectedTurnId?: string }).expectedTurnId,
    ).toBe("turn_1");
    // After the first steer rotated the id, the second steer must target turn_2.
    expect(
      (steers[1].params as { expectedTurnId?: string }).expectedTurnId,
    ).toBe("turn_2");
  });

  it("omits disabled skills from available_commands_update", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "skills/list": {
        data: [
          {
            skills: [
              { name: "deploy", description: "Deploy", enabled: true },
              { name: "goal", description: "Duplicate", enabled: true },
              { name: "danger", description: "Disabled", enabled: false },
            ],
          },
        ],
      },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

    const cmds = (
      sessionUpdates.find(
        (u: any) => u.update?.sessionUpdate === "available_commands_update",
      ) as any
    )?.update?.availableCommands;
    expect(cmds).toEqual([
      {
        name: "goal",
        description: "Set or view the goal for a long-running task",
        input: { hint: "[<objective>|clear|pause|resume]" },
      },
      { name: "compact", description: "Compact the conversation context" },
      { name: "deploy", description: "Deploy" },
    ]);
  });

  it("emits _posthog/sdk_session when a taskRunId is present", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "thr_x" } } });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/r",
      _meta: { taskRunId: "run_42" },
    } as unknown as NewSessionRequest);

    expect(extNotifications).toContainEqual({
      method: "_posthog/sdk_session",
      params: { taskRunId: "run_42", sessionId: "thr_x", adapter: "codex" },
    });
  });

  it("does not emit _posthog/sdk_session without a taskRunId", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    expect(
      extNotifications.some((n) => n.method === "_posthog/sdk_session"),
    ).toBe(false);
  });

  it("emits _posthog/turn_complete and usage breakdown on turn completion", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/r",
      _meta: { taskRunId: "run_1", systemPrompt: "be terse" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "hi" }],
    } as unknown as PromptRequest);

    stub.emit("thread/tokenUsage/updated", {
      threadId: "t",
      turnId: "turn_1",
      tokenUsage: {
        total: {
          totalTokens: 100,
          inputTokens: 60,
          cachedInputTokens: 10,
          outputTokens: 30,
          reasoningOutputTokens: 5,
        },
        modelContextWindow: 200000,
      },
    });
    stub.emit("turn/completed", { turn: { status: "completed" } });
    const result = await done;

    expect(result).toEqual({
      stopReason: "end_turn",
      usage: {
        inputTokens: 60,
        outputTokens: 30,
        cachedReadTokens: 10,
        cachedWriteTokens: 0,
        thoughtTokens: 5,
        totalTokens: 100,
      },
    });

    const turnComplete = extNotifications.find(
      (n) => n.method === "_posthog/turn_complete",
    );
    expect(turnComplete?.params).toMatchObject({
      sessionId: "t",
      stopReason: "end_turn",
      usage: {
        inputTokens: 60,
        outputTokens: 30,
        cachedReadTokens: 10,
        cachedWriteTokens: 0,
        totalTokens: 100,
      },
    });
    // The breakdown variant carries a per-source `breakdown`, not `used`.
    const breakdown = extNotifications.find(
      (n) =>
        n.method === "_posthog/usage_update" &&
        (n.params as { breakdown?: unknown }).breakdown,
    );
    expect(breakdown).toBeDefined();
  });

  it("context-usage indicator reports the latest turn, not the cumulative thread total", async () => {
    // The window-occupancy indicator must track `last`, not the cumulative `total`
    // (which over-reports the window as filling from accumulation alone).
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: { taskRunId: "run_ctx" },
    } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "hi" }],
    } as unknown as PromptRequest);

    stub.emit("thread/tokenUsage/updated", {
      tokenUsage: {
        total: {
          totalTokens: 433289,
          inputTokens: 432636,
          cachedInputTokens: 76928,
          outputTokens: 595,
        },
        last: {
          totalTokens: 189075,
          inputTokens: 111552,
          cachedInputTokens: 76928,
          outputTokens: 595,
        },
        modelContextWindow: 997500,
      },
    });
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const usageUpdate = extNotifications.find(
      (n) =>
        n.method === "_posthog/usage_update" &&
        typeof (n.params as { used?: unknown }).used === "number",
    );
    // `used` is last.totalTokens (189075), NOT total.totalTokens (433289).
    expect(usageUpdate?.params).toMatchObject({
      used: 189075,
      size: 997500,
      usage: { inputTokens: 111552, totalTokens: 189075 },
    });
  });

  it("reports codex's per-turn `last` (not the cumulative total) in turn_complete", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: { taskRunId: "run_u" },
    } as unknown as NewSessionRequest);

    // We let `last` drive the per-turn number rather than diffing the cumulative `total`.
    const t1 = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "a" }],
    } as unknown as PromptRequest);
    stub.emit("thread/tokenUsage/updated", {
      tokenUsage: {
        total: { inputTokens: 100, outputTokens: 50 },
        last: { inputTokens: 100, outputTokens: 50 },
      },
    });
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await t1;

    const t2 = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "b" }],
    } as unknown as PromptRequest);
    stub.emit("thread/tokenUsage/updated", {
      tokenUsage: {
        total: { inputTokens: 250, outputTokens: 120 },
        last: { inputTokens: 150, outputTokens: 70 },
      },
    });
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await t2;

    const tcs = extNotifications.filter(
      (n) => n.method === "_posthog/turn_complete",
    );
    expect(tcs).toHaveLength(2);
    expect(
      (tcs[0].params as { usage: Record<string, number> }).usage,
    ).toMatchObject({
      inputTokens: 100,
      outputTokens: 50,
    });
    // Turn 2 is codex's `last` (150/70) — NOT the cumulative total (250/120).
    expect(
      (tcs[1].params as { usage: Record<string, number> }).usage,
    ).toMatchObject({
      inputTokens: 150,
      outputTokens: 70,
    });
  });

  it("signals compaction start (_posthog/status) when a contextCompaction item begins", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: {},
    } as unknown as NewSessionRequest);

    stub.emit("item/started", {
      item: { type: "contextCompaction", id: "c1" },
    });

    // Mirrors the Claude adapter — the host sets isCompacting (gates steer/queue).
    const status = extNotifications.find((n) => n.method === "_posthog/status");
    expect(status?.params).toMatchObject({
      sessionId: "t",
      status: "compacting",
    });
  });

  it("emits compact_boundary + a transcript marker when the compaction item completes", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, extNotifications, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: {},
    } as unknown as NewSessionRequest);

    // The compaction item brackets it: started → in progress, completed → boundary.
    stub.emit("item/started", {
      item: { type: "contextCompaction", id: "c1" },
    });
    stub.emit("item/completed", {
      item: { type: "contextCompaction", id: "c1", summary: "…" },
    });

    // compact_boundary clears isCompacting + drains the host queue.
    expect(
      extNotifications.find((n) => n.method === "_posthog/compact_boundary")
        ?.params,
    ).toMatchObject({ sessionId: "t" });
    // ...and a user-visible marker lands in the transcript.
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "agent_message_chunk",
        content: { type: "text", text: "\n\nContext compacted." },
      },
    });
    // Exactly one boundary — the dedupe flag prevents a double-emit.
    expect(
      extNotifications.filter((n) => n.method === "_posthog/compact_boundary"),
    ).toHaveLength(1);
  });

  it("reports a failed compaction when the turn dies mid-compaction (no stuck isCompacting)", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      _meta: {},
    } as unknown as NewSessionRequest);

    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    // A fatal error ends the turn before item/completed; failure recovery clears isCompacting.
    stub.emit("item/started", {
      item: { type: "contextCompaction", id: "c1" },
    });
    stub.emit("error", { willRetry: false, error: { message: "boom" } });
    await expect(done).rejects.toThrow(
      "The agent stopped before completing this request: boom",
    );

    expect(extNotifications).toContainEqual({
      method: "_posthog/status",
      params: { sessionId: "t", status: "compacting_failed", error: "boom" },
    });
    expect(
      extNotifications.some((n) => n.method === "_posthog/compact_boundary"),
    ).toBe(false);
  });

  it("loadSession resumes the thread and returns configOptions", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t1" } },
      "thread/resume": { thread: { id: "t1" } },
    });
    const { client, extNotifications } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

    const res = await agent.loadSession({
      sessionId: "t1",
      cwd: "/r",
      mcpServers: [],
      _meta: { taskRunId: "run_load" },
    } as unknown as Parameters<typeof agent.loadSession>[0]);

    const resumeReq = stub.requests.find((r) => r.method === "thread/resume");
    expect(resumeReq?.params).toMatchObject({ threadId: "t1" });
    expect((res.configOptions as any[]).length).toBeGreaterThan(0);
    // loadSession replays sdk_session so post-reload task tracking still works.
    expect(extNotifications).toContainEqual({
      method: "_posthog/sdk_session",
      params: { taskRunId: "run_load", sessionId: "t1", adapter: "codex" },
    });
  });

  it("loadSession replays the resumed thread's persisted transcript", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t1" } },
      "thread/resume": {
        thread: {
          id: "t1",
          turns: [
            {
              items: [
                {
                  type: "userMessage",
                  id: "u1",
                  content: [{ type: "text", text: "fix the bug" }],
                },
                {
                  type: "commandExecution",
                  id: "c1",
                  command: "ls",
                  status: "completed",
                },
                { type: "agentMessage", id: "a1", text: "fixed it" },
              ],
            },
          ],
        },
      },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

    await agent.loadSession({
      sessionId: "t1",
      cwd: "/r",
      mcpServers: [],
    } as unknown as Parameters<typeof agent.loadSession>[0]);

    const kinds = (sessionUpdates as any[]).map((u) => u.update?.sessionUpdate);
    expect(kinds).toEqual(
      expect.arrayContaining([
        "user_message_chunk",
        "tool_call",
        "agent_message_chunk",
      ]),
    );
    expect(sessionUpdates).toContainEqual({
      sessionId: "t1",
      update: {
        sessionUpdate: "user_message_chunk",
        content: { type: "text", text: "fix the bug" },
      },
    });
  });

  it("restores subagent relationships from resumed thread history", async () => {
    const stub = makeStubRpc({
      initialize: {},
      "thread/resume": {
        thread: {
          id: "t1",
          turns: [
            {
              items: [
                {
                  type: "collabAgentToolCall",
                  id: "spawn_1",
                  tool: "spawnAgent",
                  receiverThreadIds: ["subagent_1"],
                  status: "completed",
                },
              ],
            },
          ],
        },
      },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    await agent.initialize(init);
    await agent.resumeSession({
      sessionId: "t1",
      cwd: "/r",
      mcpServers: [],
    } as unknown as Parameters<typeof agent.resumeSession>[0]);

    stub.emit("item/agentMessage/delta", {
      threadId: "subagent_1",
      turnId: "subagent_turn_1",
      itemId: "message_1",
      delta: "still working",
    });

    expect(JSON.stringify(sessionUpdates)).toContain(
      '"parentToolCallId":"spawn_1"',
    );
  });

  it("forwards additionalDirectories to thread/start as writable_roots", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({
      cwd: "/repo",
      additionalDirectories: ["/repo/pkg-a", "/repo/pkg-b"],
    } as unknown as NewSessionRequest);

    const threadStart = stub.requests.find((r) => r.method === "thread/start");
    expect(threadStart?.params).toMatchObject({
      config: {
        sandbox_workspace_write: {
          writable_roots: ["/repo/pkg-a", "/repo/pkg-b"],
        },
      },
    });
  });

  it("carries an image block through to turn/start input", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [
        { type: "text", text: "look at this" },
        { type: "image", data: "aGVsbG8=", mimeType: "image/png" },
      ],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(turnStart?.params).toMatchObject({
      input: [
        { type: "text", text: "look at this", text_elements: [] },
        { type: "image", url: "data:image/png;base64,aGVsbG8=" },
      ],
    });
  });

  it("prepends _meta.prContext to the forwarded turn input but not the echo", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "fix the bug" }],
      _meta: { prContext: "PR #123 is open; review before editing." },
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    // prContext is prepended to the FORWARDED prompt (parity with claude + codex-acp).
    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(
      (turnStart?.params as { input: Array<{ text?: string }> }).input,
    ).toEqual([
      {
        type: "text",
        text: "PR #123 is open; review before editing.",
        text_elements: [],
      },
      { type: "text", text: "fix the bug", text_elements: [] },
    ]);
    // The echoed user turn shows only the real message (no prContext prefix).
    const echoes = (sessionUpdates as any[]).filter(
      (u) => u.update?.sessionUpdate === "user_message_chunk",
    );
    expect(echoes).toEqual([
      {
        sessionId: "t",
        update: {
          sessionUpdate: "user_message_chunk",
          content: { type: "text", text: "fix the bug" },
        },
      },
    ]);
  });

  it("injects _meta.localSkillContext in place of the bare skill command, echo unchanged", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "/my-skill do the thing" }],
      _meta: {
        localSkillContext: "BEGIN SKILL my-skill ... END SKILL",
        localSkillName: "my-skill",
      },
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(
      (turnStart?.params as { input: Array<{ text?: string }> }).input,
    ).toEqual([
      {
        type: "text",
        text: "BEGIN SKILL my-skill ... END SKILL",
        text_elements: [],
      },
    ]);
    // The echoed user turn still shows what the user actually typed.
    const echoes = (sessionUpdates as any[]).filter(
      (u) => u.update?.sessionUpdate === "user_message_chunk",
    );
    expect(echoes).toEqual([
      {
        sessionId: "t",
        update: {
          sessionUpdate: "user_message_chunk",
          content: { type: "text", text: "/my-skill do the thing" },
        },
      },
    ]);
  });

  it("orders prContext before localSkillContext and keeps non-command chunks", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [
        { type: "text", text: "/my-skill" },
        { type: "text", text: "also check the README" },
      ],
      _meta: {
        prContext: "PR #123 is open.",
        localSkillContext: "SKILL DEFINITION",
        localSkillName: "my-skill",
      },
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(
      (turnStart?.params as { input: Array<{ text?: string }> }).input,
    ).toEqual([
      { type: "text", text: "PR #123 is open.", text_elements: [] },
      { type: "text", text: "SKILL DEFINITION", text_elements: [] },
      { type: "text", text: "also check the README", text_elements: [] },
    ]);
  });

  it("injects localSkillContext without a skill name and keeps the message text", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    // a mid-message mention has no command chunk to strip, so no localSkillName
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "please use /my-skill for this" }],
      _meta: { localSkillContext: "ATTACHED SKILLS CONTEXT" },
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    const turnStart = stub.requests.find((r) => r.method === "turn/start");
    expect(
      (turnStart?.params as { input: Array<{ text?: string }> }).input,
    ).toEqual([
      { type: "text", text: "ATTACHED SKILLS CONTEXT", text_elements: [] },
      {
        type: "text",
        text: "please use /my-skill for this",
        text_elements: [],
      },
    ]);
  });

  it("echoes an image-only user turn as a user_message_chunk", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client, sessionUpdates } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const image = { type: "image", data: "aGVsbG8=", mimeType: "image/png" };
    const done = agent.prompt({
      sessionId: "t",
      prompt: [image],
    } as unknown as PromptRequest);
    stub.emit("turn/completed", { turn: { status: "completed" } });
    await done;

    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: { sessionUpdate: "user_message_chunk", content: image },
    });
  });

  it("routes item/tool/requestUserInput through the richer-approval handler", async () => {
    const stub = makeStubRpc({ "thread/start": { thread: { id: "t" } } });
    const { client } = makeFakeClient({
      outcome: "selected",
      optionId: "option_0",
    });
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });

    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const response = await stub.invokeRequest("item/tool/requestUserInput", {
      threadId: "t",
      turnId: "turn_1",
      itemId: "i1",
      questions: [
        {
          id: "q1",
          header: "Pick",
          question: "Which one?",
          isOther: false,
          isSecret: false,
          options: [
            { label: "A", description: "" },
            { label: "B", description: "" },
          ],
        },
      ],
      autoResolutionMs: null,
    });

    // The richer handler returns a typed { answers } object, not a decision string.
    expect(response).toEqual({ answers: { q1: { answers: ["A"] } } });
  });

  // --- Plan-mode implementation handoff ------------------------------------

  async function waitUntil(cond: () => boolean): Promise<void> {
    for (let i = 0; i < 50 && !cond(); i++) {
      await new Promise((r) => setImmediate(r));
    }
  }

  // permissionOutcome may be a value or a function (per-call, e.g. a pending promise).
  function makePlanAgent(
    permissionOutcome: unknown,
    options: {
      rejectPlanToolUpdates?: boolean;
      stallPlanToolUpdates?: boolean;
      rpc?: Record<string, unknown>;
    } = {},
  ) {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "t" } },
      "turn/start": { turn: { id: "turn_1" } },
      ...options.rpc,
    });
    const sessionUpdates: Array<{ update?: Record<string, unknown> }> = [];
    const extNotifications: Array<{ method: string; params: unknown }> = [];
    const permissionRequests: Array<{
      toolCall: Record<string, unknown>;
      options: Array<{ optionId?: string; kind?: string }>;
    }> = [];
    const client = {
      sessionUpdate: async (n: unknown) => {
        const notification = n as { update?: Record<string, unknown> };
        if (
          notification.update?.sessionUpdate === "tool_call" ||
          notification.update?.sessionUpdate === "tool_call_update"
        ) {
          if (options.rejectPlanToolUpdates) {
            throw new Error("renderer disconnected");
          }
          if (options.stallPlanToolUpdates) {
            return new Promise(() => {});
          }
        }
        sessionUpdates.push(notification);
      },
      requestPermission: async (params: {
        toolCall: Record<string, unknown>;
        options: Array<{ optionId?: string; kind?: string }>;
      }) => {
        permissionRequests.push(params);
        return typeof permissionOutcome === "function"
          ? permissionOutcome()
          : permissionOutcome;
      },
      extNotification: async (method: string, params: unknown) => {
        extNotifications.push({ method, params });
      },
    } as unknown as AgentSideConnection;
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      model: "gpt-5.5",
      rpcFactory: stub.factory,
    });
    return {
      agent,
      stub,
      sessionUpdates,
      extNotifications,
      permissionRequests,
    };
  }

  // Wrapped in an object: returning the pending promise directly would make
  // the caller's await adopt it and block until the whole prompt finishes.
  async function startPlanTurn(
    agent: CodexAppServerAgent,
    stub: ReturnType<typeof makeStubRpc>,
    meta?: Record<string, unknown>,
  ): Promise<{ done: ReturnType<CodexAppServerAgent["prompt"]> }> {
    await agent.newSession({
      cwd: "/r",
      ...(meta ? { _meta: meta } : {}),
    } as unknown as NewSessionRequest);
    await agent.setSessionConfigOption({
      configId: "mode",
      value: "plan",
      sessionId: "t",
    } as any);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "plan a refactor" }],
    } as unknown as PromptRequest);
    await waitUntil(
      () => stub.requests.filter((r) => r.method === "turn/start").length >= 1,
    );
    return { done };
  }

  it("offers the implement handoff from the streamed plan and runs the implementation in auto", async () => {
    const { agent, stub, sessionUpdates, permissionRequests } = makePlanAgent({
      outcome: { outcome: "selected", optionId: "auto" },
    });
    const { done } = await startPlanTurn(agent, stub);

    // codex 0.140 can stream the proposal without a completed plan item.
    stub.emit("item/plan/delta", {
      itemId: "p1",
      delta: "# The plan\n\n",
    });
    stub.emit("item/plan/delta", { itemId: "p1", delta: "1. do it" });
    stub.emit("item/completed", {
      item: {
        type: "agentMessage",
        id: "a1",
        text: "The implementation plan is ready.",
      },
    });
    stub.emit("thread/tokenUsage/updated", {
      tokenUsage: {
        last: {
          totalTokens: 30,
          inputTokens: 20,
          outputTokens: 10,
          reasoningOutputTokens: 2,
        },
      },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });

    // The accepted handoff starts the implementation turn inside the same prompt().
    await waitUntil(
      () => stub.requests.filter((r) => r.method === "turn/start").length >= 2,
    );
    stub.emit("thread/tokenUsage/updated", {
      tokenUsage: {
        last: {
          totalTokens: 50,
          inputTokens: 35,
          cachedInputTokens: 5,
          outputTokens: 10,
          reasoningOutputTokens: 3,
        },
      },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    expect(await done).toEqual({
      stopReason: "end_turn",
      usage: {
        inputTokens: 55,
        outputTokens: 20,
        cachedReadTokens: 5,
        cachedWriteTokens: 0,
        thoughtTokens: 5,
        totalTokens: 80,
      },
    });

    // The approval renders as the plan-approval UI (switch_mode + the plan text).
    expect(permissionRequests).toHaveLength(1);
    expect(permissionRequests[0].toolCall).toMatchObject({
      toolCallId: "p1:implement",
      kind: "switch_mode",
      rawInput: { plan: "# The plan\n\n1. do it" },
    });
    expect(permissionRequests[0].options.map((o) => o.optionId)).toContain(
      "auto",
    );
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "tool_call",
        toolCallId: "p1:implement",
        title: "Ready to code?",
        kind: "switch_mode",
        content: [
          {
            type: "content",
            content: { type: "text", text: "# The plan\n\n" },
          },
        ],
        rawInput: { plan: "# The plan\n\n" },
        status: "in_progress",
      },
    });
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "tool_call_update",
        toolCallId: "p1:implement",
        status: "in_progress",
        content: [
          {
            type: "content",
            content: { type: "text", text: "# The plan\n\n1. do it" },
          },
        ],
        rawInput: { plan: "# The plan\n\n1. do it" },
      },
    });
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "tool_call_update",
        toolCallId: "p1:implement",
        status: "completed",
      },
    });
    expect(
      sessionUpdates.some((notification) => {
        if (notification.update?.sessionUpdate !== "agent_message_chunk") {
          return false;
        }
        const content = notification.update.content as
          | { type?: string; text?: string }
          | undefined;
        return content?.text?.includes("# The plan") === true;
      }),
    ).toBe(false);

    // Mode flipped to auto and the host was told.
    expect(sessionUpdates).toContainEqual(
      expect.objectContaining({
        update: { sessionUpdate: "current_mode_update", currentModeId: "auto" },
      }),
    );

    // The implementation turn runs with auto's policies and an echoed kickoff message.
    const turnStarts = stub.requests.filter((r) => r.method === "turn/start");
    expect(turnStarts[1].params).toMatchObject({
      input: [{ type: "text", text: "Implement the plan." }],
      approvalPolicy: "on-request",
      sandboxPolicy: sandboxPolicyFor("auto"),
      collaborationMode: { mode: "default", settings: { model: "gpt-5.5" } },
    });
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "user_message_chunk",
        content: { type: "text", text: "Implement the plan." },
      },
    });
  });

  it("coalesces streamed plan snapshots in notification history", async () => {
    const { agent, stub } = makePlanAgent({
      outcome: { outcome: "selected", optionId: "reject_with_feedback" },
    });
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/plan/delta", { itemId: "p1", delta: "first" });
    stub.emit("item/plan/delta", { itemId: "p1", delta: " second" });
    stub.emit("item/plan/delta", { itemId: "p1", delta: " third" });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await done;

    const session = (
      agent as unknown as {
        session: {
          notificationHistory: Array<{ update?: Record<string, unknown> }>;
        };
      }
    ).session;
    const streamedUpdates = session.notificationHistory.filter(
      (notification) =>
        notification.update?.sessionUpdate === "tool_call_update" &&
        notification.update.status === "in_progress",
    );
    expect(streamedUpdates).toHaveLength(1);
    expect(streamedUpdates[0].update?.rawInput).toEqual({
      plan: "first second third",
    });
  });

  it("caps streamed plans before rendering or storing them", async () => {
    const { agent, stub, permissionRequests, sessionUpdates } = makePlanAgent({
      outcome: { outcome: "selected", optionId: "reject_with_feedback" },
    });
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/plan/delta", { itemId: "p1", delta: "a".repeat(75_000) });
    stub.emit("item/plan/delta", { itemId: "p1", delta: "b".repeat(75_000) });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await done;

    const renderedPlans = sessionUpdates.flatMap((notification) => {
      const rawInput = notification.update?.rawInput as
        | { plan?: unknown }
        | undefined;
      return typeof rawInput?.plan === "string" ? [rawInput.plan] : [];
    });
    const approvalPlan = permissionRequests[0].toolCall.rawInput as {
      plan: string;
    };
    expect(renderedPlans.every((plan) => plan.length <= 100_000)).toBe(true);
    expect(approvalPlan.plan).toHaveLength(100_000);
  });

  it("recovers a rejected reasoning item in the plan implementation turn", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "codex-home-"));
    const rolloutPath = path.join(dir, "rollout-2026-01-01T00-00-00-t.jsonl");
    fs.writeFileSync(
      rolloutPath,
      `${JSON.stringify({ type: "session_meta", payload: { id: "t" } })}\n`,
    );
    let turns = 0;
    const { agent, stub } = makePlanAgent(
      { outcome: { outcome: "selected", optionId: "auto" } },
      {
        rpc: {
          "thread/start": { thread: { id: "t", path: rolloutPath } },
          "turn/start": () => ({ turn: { id: `turn_${++turns}` } }),
          "thread/fork": { thread: { id: "t-fork" } },
        },
      },
    );
    const { done } = await startPlanTurn(agent, stub);
    stub.emit("item/plan/delta", { itemId: "p1", delta: "# The plan" });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await vi.waitFor(() => expect(turns).toBe(2));

    stub.emit("error", rejectedReasoningError);
    await vi.waitFor(() => expect(turns).toBe(3));
    stub.emit("turn/completed", {
      turn: { id: "turn_3", status: "completed" },
    });

    await expect(done).resolves.toMatchObject({ stopReason: "end_turn" });
    expect(
      stub.requests.filter((r) => r.method === "turn/start").at(-1)?.params,
    ).toMatchObject({ threadId: "t-fork" });
  });

  it("stays in plan mode when the handoff is rejected without feedback", async () => {
    const { agent, stub, sessionUpdates, permissionRequests } = makePlanAgent({
      outcome: { outcome: "selected", optionId: "reject_with_feedback" },
    });
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });

    expect((await done).stopReason).toBe("end_turn");
    expect(permissionRequests).toHaveLength(1);
    expect(sessionUpdates).toContainEqual({
      sessionId: "t",
      update: {
        sessionUpdate: "tool_call_update",
        toolCallId: "p1:implement",
        status: "failed",
      },
    });
    // No implementation turn started; the picker stays on plan.
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
  });

  it("settles the handoff when plan tool-call updates cannot be delivered", async () => {
    const { agent, stub, permissionRequests } = makePlanAgent(
      {
        outcome: { outcome: "selected", optionId: "reject_with_feedback" },
      },
      { rejectPlanToolUpdates: true },
    );
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });

    expect((await done).stopReason).toBe("end_turn");
    expect(permissionRequests).toHaveLength(1);
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
  });

  it("does not block the handoff when plan tool-call updates never settle", async () => {
    const { agent, stub, permissionRequests } = makePlanAgent(
      {
        outcome: { outcome: "selected", optionId: "reject_with_feedback" },
      },
      { stallPlanToolUpdates: true },
    );
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/plan/delta", { itemId: "p1", delta: "# The plan" });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });

    expect((await done).stopReason).toBe("end_turn");
    expect(permissionRequests).toHaveLength(1);
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
  });

  it("feeds handoff feedback into another plan turn", async () => {
    const { agent, stub, permissionRequests } = makePlanAgent({
      outcome: { outcome: "selected", optionId: "reject_with_feedback" },
      _meta: { customInput: "cover the migration path too" },
    });
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });

    // The feedback re-enters planning; the revised turn ends without a new plan.
    await waitUntil(
      () => stub.requests.filter((r) => r.method === "turn/start").length >= 2,
    );
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    expect((await done).stopReason).toBe("end_turn");

    expect(permissionRequests).toHaveLength(1);
    const turnStarts = stub.requests.filter((r) => r.method === "turn/start");
    expect(turnStarts[1].params).toMatchObject({
      input: [{ type: "text", text: "cover the migration path too" }],
      // Still planning: the follow-up keeps plan collaboration + the read-only sandbox.
      collaborationMode: { mode: "plan", settings: { model: "gpt-5.5" } },
      sandboxPolicy: { type: "readOnly", networkAccess: true },
    });
  });

  it("skips the handoff when a plan turn ends without a proposed plan", async () => {
    const { agent, stub, permissionRequests } = makePlanAgent({
      outcome: { outcome: "selected", optionId: "auto" },
    });
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    expect((await done).stopReason).toBe("end_turn");
    expect(permissionRequests).toHaveLength(0);
  });

  it("skips the handoff outside plan mode even if codex emits a plan item", async () => {
    const { agent, stub, permissionRequests } = makePlanAgent({
      outcome: { outcome: "selected", optionId: "auto" },
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);
    const done = agent.prompt({
      sessionId: "t",
      prompt: [{ type: "text", text: "go" }],
    } as unknown as PromptRequest);
    await waitUntil(
      () => stub.requests.filter((r) => r.method === "turn/start").length >= 1,
    );

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    expect((await done).stopReason).toBe("end_turn");
    expect(permissionRequests).toHaveLength(0);
  });

  it("defers the cloud idle signal until the handoff settles", async () => {
    let resolvePermission: (v: unknown) => void = () => {};
    const { agent, stub, extNotifications, permissionRequests } = makePlanAgent(
      () =>
        new Promise((resolve) => {
          resolvePermission = resolve;
        }),
    );
    const { done } = await startPlanTurn(agent, stub, { taskRunId: "run_1" });

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await waitUntil(() => permissionRequests.length === 1);

    // The plan turn ended, but the prompt is still busy in the handoff — no idle yet.
    expect(
      extNotifications.filter((n) => n.method === "_posthog/turn_complete"),
    ).toHaveLength(0);

    resolvePermission({ outcome: { outcome: "selected", optionId: "auto" } });
    await waitUntil(
      () => stub.requests.filter((r) => r.method === "turn/start").length >= 2,
    );
    stub.emit("turn/completed", {
      turn: { id: "turn_2", status: "completed" },
    });
    expect((await done).stopReason).toBe("end_turn");

    // Exactly one idle signal, from the implementation turn's completion.
    const idle = extNotifications.filter(
      (n) => n.method === "_posthog/turn_complete",
    );
    expect(idle).toHaveLength(1);
    expect((idle[0].params as { stopReason?: string }).stopReason).toBe(
      "end_turn",
    );
  });

  it("cancel settles a pending handoff: prompt returns cancelled and idle emits once", async () => {
    const { agent, stub, extNotifications, permissionRequests } = makePlanAgent(
      // The approval UI never answers.
      () => new Promise(() => {}),
    );
    const { done } = await startPlanTurn(agent, stub, { taskRunId: "run_1" });

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await waitUntil(() => permissionRequests.length === 1);

    await agent.cancel({ sessionId: "t" } as never);
    expect((await done).stopReason).toBe("cancelled");
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
    const idle = extNotifications.filter(
      (n) => n.method === "_posthog/turn_complete",
    );
    expect(idle).toHaveLength(1);
    expect((idle[0].params as { stopReason?: string }).stopReason).toBe(
      "cancelled",
    );
  });

  it("ignores an accept that arrives after cancellation", async () => {
    let resolvePermission: (v: unknown) => void = () => {};
    const { agent, stub, sessionUpdates, permissionRequests } = makePlanAgent(
      () =>
        new Promise((resolve) => {
          resolvePermission = resolve;
        }),
    );
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await waitUntil(() => permissionRequests.length === 1);

    await agent.cancel({ sessionId: "t" } as never);
    expect((await done).stopReason).toBe("cancelled");

    // The approval UI answers too late: no implementation turn, no mode switch.
    resolvePermission({ outcome: { outcome: "selected", optionId: "auto" } });
    for (let i = 0; i < 5; i++) {
      await new Promise((r) => setImmediate(r));
    }
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
    expect(
      sessionUpdates.filter(
        (u) =>
          u.update?.sessionUpdate === "current_mode_update" &&
          u.update?.currentModeId === "auto",
      ),
    ).toHaveLength(0);
  });

  it("closes a pending handoff as cancelled and emits cancelled idle", async () => {
    const { agent, stub, extNotifications, permissionRequests } = makePlanAgent(
      () => new Promise(() => {}),
    );
    const { done } = await startPlanTurn(agent, stub, { taskRunId: "run_1" });

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await waitUntil(() => permissionRequests.length === 1);

    await agent.closeSession();
    expect((await done).stopReason).toBe("cancelled");
    const idle = extNotifications.filter(
      (n) => n.method === "_posthog/turn_complete",
    );
    expect(idle).toHaveLength(1);
    expect((idle[0].params as { stopReason?: string }).stopReason).toBe(
      "cancelled",
    );
  });

  it("keeps a newer restrictive mode when a stale handoff is accepted", async () => {
    let resolvePermission: (v: unknown) => void = () => {};
    const { agent, stub, sessionUpdates, permissionRequests } = makePlanAgent(
      () =>
        new Promise((resolve) => {
          resolvePermission = resolve;
        }),
    );
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await waitUntil(() => permissionRequests.length === 1);

    await agent.setSessionConfigOption({
      configId: "mode",
      value: "read-only",
      sessionId: "t",
    } as any);
    expect((await done).stopReason).toBe("end_turn");

    resolvePermission({ outcome: { outcome: "selected", optionId: "auto" } });
    for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
    expect(sessionUpdates).toContainEqual(
      expect.objectContaining({
        update: {
          sessionUpdate: "current_mode_update",
          currentModeId: "read-only",
        },
      }),
    );
    expect(
      sessionUpdates.filter(
        (u) =>
          u.update?.sessionUpdate === "current_mode_update" &&
          u.update?.currentModeId === "auto",
      ),
    ).toHaveLength(0);
  });

  it("ignores a response selecting an option that was not offered", async () => {
    const { agent, stub, sessionUpdates } = makePlanAgent({
      // Never offered by the handoff — must not switch modes or implement.
      outcome: { outcome: "selected", optionId: "bypassPermissions" },
    });
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    expect((await done).stopReason).toBe("end_turn");
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
    expect(
      sessionUpdates.filter(
        (u) =>
          u.update?.sessionUpdate === "current_mode_update" &&
          u.update?.currentModeId !== "plan",
      ),
    ).toHaveLength(0);
  });

  it("explains how to recover when the approval prompt fails", async () => {
    const { agent, stub, sessionUpdates } = makePlanAgent(() =>
      Promise.reject(new Error("permission UI unavailable")),
    );
    const { done } = await startPlanTurn(agent, stub);

    stub.emit("item/completed", {
      item: { type: "plan", id: "p1", text: "# The plan" },
    });
    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    expect((await done).stopReason).toBe("end_turn");

    const texts = sessionUpdates.map(
      (u) => (u.update?.content as { text?: string } | undefined)?.text ?? "",
    );
    expect(texts.some((t) => t.includes("Still in Plan mode"))).toBe(true);
    expect(stub.requests.filter((r) => r.method === "turn/start")).toHaveLength(
      1,
    );
  });

  it("refresh_session rebinds mcp_servers on the live thread, keeping local tools", async () => {
    vi.stubEnv("POSTHOG_TASK_RUN_ID", "run-1");
    const actualFs = await vi.importActual<typeof fs>("node:fs");
    vi.mocked(fs.existsSync).mockImplementation(
      (path) =>
        String(path).endsWith(
          "/adapters/codex-app-server/local-tools-mcp-server.js",
        ) || actualFs.existsSync(path),
    );
    const stub = makeStubRpc({
      "hooks/list": {
        data: [
          {
            hooks: [
              {
                key: "session:pre_tool_use:0:0",
                currentHash: "memory-hash",
                source: "sessionFlags",
                eventName: "preToolUse",
                matcher: "Bash|Agent",
                handlerType: "mcpTool",
                server: "posthog-code-tools",
                tool: "sandbox_memory_hook",
              },
            ],
          },
        ],
      },
      "thread/start": { thread: { id: "t" } },
      "thread/resume": { thread: { id: "t" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({
      cwd: "/r",
      mcpServers: [
        {
          name: "posthog",
          url: "https://mcp.posthog.com/mcp",
          headers: [{ name: "Authorization", value: "Bearer stale" }],
        },
      ],
    } as unknown as NewSessionRequest);

    await expect(
      agent.extMethod("_posthog/refresh_session", {
        mcpServers: [
          {
            name: "posthog",
            url: "https://mcp.posthog.com/mcp",
            headers: [{ name: "Authorization", value: "Bearer fresh" }],
          },
        ],
      }),
    ).resolves.toEqual({ refreshed: true });

    const mcpServersFor = (method: string) =>
      (
        stub.requests.find((r) => r.method === method)?.params as
          | { config?: { mcp_servers?: Record<string, unknown> } }
          | undefined
      )?.config?.mcp_servers ?? {};
    const resume = stub.requests.find((r) => r.method === "thread/resume");
    expect(resume?.params).toMatchObject({ threadId: "t" });
    for (const method of ["thread/start", "thread/resume"]) {
      expect(
        stub.requests.find((r) => r.method === method)?.params,
      ).toMatchObject({
        config: {
          "hooks.state": {
            "session:pre_tool_use:0:0": { trusted_hash: "memory-hash" },
          },
        },
      });
    }
    expect(mcpServersFor("thread/resume").posthog).toMatchObject({
      http_headers: { Authorization: "Bearer fresh" },
    });
    expect(Object.keys(mcpServersFor("thread/resume"))).toEqual(
      Object.keys(mcpServersFor("thread/start")),
    );
  });

  it("refresh_session is refused while a turn is in flight", async () => {
    const stub = makeStubRpc({
      "thread/start": { thread: { id: "thr_1" } },
      "turn/start": { turn: { id: "turn_1" } },
    });
    const { client } = makeFakeClient();
    const agent = new CodexAppServerAgent(client, {
      processOptions: { binaryPath: "/x/codex" },
      rpcFactory: stub.factory,
    });
    await agent.newSession({ cwd: "/r" } as unknown as NewSessionRequest);

    const promptDone = agent.prompt({
      sessionId: "thr_1",
      prompt: [{ type: "text", text: "hello" }],
    } as unknown as PromptRequest);
    await waitUntil(() => stub.requests.some((r) => r.method === "turn/start"));

    await expect(
      agent.extMethod("_posthog/refresh_session", { mcpServers: [] }),
    ).rejects.toMatchObject({ code: -32002 });
    expect(stub.requests.some((r) => r.method === "thread/resume")).toBe(false);

    stub.emit("turn/completed", {
      turn: { id: "turn_1", status: "completed" },
    });
    await promptDone;
  });
});
