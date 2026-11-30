import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SpanKind, SpanStatusCode } from "@opentelemetry/api";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mapNotificationToLogRecord, OtelRunTelemetry } from "./otel-telemetry";
import type { StoredNotification } from "./types";

const mockLogExport = vi.fn((_logs, callback) => {
  callback({ code: 0 }); // Success
});

const mockSpanExport = vi.fn((_spans, callback) => {
  callback({ code: 0 }); // Success
});

const mockLogShutdown = vi.fn(() => Promise.resolve());
const mockSpanShutdown = vi.fn(() => Promise.resolve());

vi.mock("@opentelemetry/exporter-logs-otlp-http", () => ({
  OTLPLogExporter: class {
    export = mockLogExport;
    shutdown = mockLogShutdown;
  },
}));

vi.mock("@opentelemetry/exporter-trace-otlp-http", () => ({
  OTLPTraceExporter: class {
    export = mockSpanExport;
    shutdown = mockSpanShutdown;
  },
}));

const RUN_ID = "0190a5f0-7c3e-7d2a-9b1c-3f4e5d6c7b8a";

const RESOURCE = {
  taskId: "task-123",
  runId: RUN_ID,
  deviceType: "cloud" as const,
  teamId: 42,
  userId: 7,
  distinctId: "distinct-1",
  adapter: "claude",
  mode: "background",
  agentVersion: "1.2.3",
};

function makeEntry(
  method: string,
  params?: Record<string, unknown>,
): StoredNotification {
  return {
    type: "notification",
    timestamp: "2026-07-06T12:00:00.000Z",
    notification: { jsonrpc: "2.0", method, params },
  };
}

function sessionUpdate(update: Record<string, unknown>): StoredNotification {
  return makeEntry("session/update", { update });
}

interface ExportedLog {
  body: string;
  attributes: Record<string, unknown>;
  resource: { attributes: Record<string, unknown> };
  spanContext?: { traceId: string; spanId: string };
}

interface ExportedSpan {
  name: string;
  resource: { attributes: Record<string, unknown> };
  kind: number;
  status: { code: number; message?: string };
  attributes: Record<string, unknown>;
  parentSpanContext?: { spanId: string };
  spanContext: () => { traceId: string; spanId: string };
}

function exportedLogs(): ExportedLog[] {
  return mockLogExport.mock.calls.flatMap((call) => call[0]);
}

function exportedSpans(): ExportedSpan[] {
  return mockSpanExport.mock.calls.flatMap((call) => call[0]);
}

function spanByName(name: string): ExportedSpan {
  const span = exportedSpans().find((s) => s.name === name);
  expect(span, `span ${name} should be exported`).toBeDefined();
  return span as ExportedSpan;
}

describe("OtelRunTelemetry", () => {
  beforeEach(() => {
    mockLogExport.mockClear();
    mockSpanExport.mockClear();
    mockLogShutdown.mockClear();
    mockSpanShutdown.mockClear();
  });

  describe("mapNotificationToLogRecord", () => {
    it.each([
      {
        name: "run_started",
        entry: makeEntry("_posthog/run_started", {
          agentVersion: "1.0.0",
          sessionId: "acp-1",
        }),
        body: "run started",
        attrs: {
          event_type: "_posthog/run_started",
          agent_version: "1.0.0",
          session_id: "acp-1",
        },
      },
      {
        name: "session_log_gap",
        entry: makeEntry("_posthog/session_log_gap", { droppedCount: 2 }),
        severityText: "WARN",
        body: "session log gap",
        attrs: { dropped_count: 2 },
      },
      {
        name: "double-prefixed extension method",
        entry: makeEntry("__posthog/run_started", {}),
        body: "run started",
        attrs: { event_type: "_posthog/run_started" },
      },
      {
        name: "sdk_session",
        entry: makeEntry("_posthog/sdk_session", {
          adapter: "claude",
          sessionId: "acp-1",
        }),
        body: "sdk session created (claude)",
        attrs: { adapter: "claude", session_id: "acp-1" },
      },
      {
        name: "usage_update with numeric cost",
        entry: makeEntry("_posthog/usage_update", {
          used: {
            inputTokens: 100,
            outputTokens: 20,
            cachedReadTokens: 5,
            cachedWriteTokens: 2,
          },
          cost: 0.42,
        }),
        body: "usage update",
        attrs: {
          tokens_input: 100,
          tokens_output: 20,
          tokens_cached_read: 5,
          tokens_cached_write: 2,
          cost_usd: 0.42,
        },
      },
      {
        name: "usage_update with cost object",
        entry: makeEntry("_posthog/usage_update", {
          cost: { amount: 1.5, currency: "USD" },
        }),
        body: "usage update",
        attrs: { cost_usd: 1.5 },
      },
      {
        name: "turn_complete",
        entry: makeEntry("_posthog/turn_complete", { stopReason: "end_turn" }),
        body: "turn complete (end_turn)",
        attrs: { stop_reason: "end_turn" },
      },
      {
        name: "task_complete",
        entry: makeEntry("_posthog/task_complete", {}),
        body: "task complete",
        attrs: { event_type: "_posthog/task_complete" },
      },
      {
        name: "error",
        entry: makeEntry("_posthog/error", {
          source: "agent_server",
          stopReason: "error",
          error: "boom",
        }),
        severityText: "ERROR",
        body: "run error",
        attrs: { error_source: "agent_server", stop_reason: "error" },
      },
      {
        name: "initialization_failed",
        entry: makeEntry("_posthog/initialization_failed", {
          runtimeAdapter: "codex",
          initializationPhase: "session_setup",
          initMs: 12_345,
          requestedModel: "gpt-5.2-codex",
          gatewayConfigured: true,
          errorType: "timeout",
          timeoutMs: 30_000,
          errorDetail: "SECRET provider response",
        }),
        severityText: "ERROR",
        body: "agent initialization failed",
        attrs: {
          runtime_adapter: "codex",
          initialization_phase: "session_setup",
          init_ms: 12_345,
          requested_model: "gpt-5.2-codex",
          gateway_configured: true,
          error_type: "timeout",
          timeout_ms: 30_000,
        },
      },
      {
        name: "progress",
        entry: makeEntry("_posthog/progress", {
          group: "setup:run-1",
          step: "agent",
          status: "completed",
          label: "Started agent",
        }),
        body: "progress: agent completed (Started agent)",
        attrs: {
          progress_group: "setup:run-1",
          progress_step: "agent",
          progress_status: "completed",
        },
      },
      {
        name: "branch_created",
        entry: makeEntry("_posthog/branch_created", { branch: "b1" }),
        body: "branch created",
        attrs: { branch: "b1" },
      },
      {
        name: "permission_request without tool content",
        entry: makeEntry("_posthog/permission_request", {
          requestId: "r1",
          toolCallId: "t1",
          toolCall: { title: "rm -rf /" },
        }),
        body: "permission request",
        attrs: { request_id: "r1", tool_call_id: "t1" },
      },
      {
        name: "tool_call start",
        entry: sessionUpdate({
          sessionUpdate: "tool_call",
          toolCallId: "t1",
          kind: "execute",
          status: "pending",
          title: "Run tests",
          _meta: { claudeCode: { toolName: "Bash" } },
        }),
        body: "tool call started (execute)",
        attrs: {
          session_update_type: "tool_call",
          tool_call_id: "t1",
          tool_kind: "execute",
          tool_name: "Bash",
          tool_status: "pending",
        },
      },
      {
        name: "terminal tool_call_update completed",
        entry: sessionUpdate({
          sessionUpdate: "tool_call_update",
          toolCallId: "t1",
          status: "completed",
        }),
        body: "tool call completed",
        attrs: { tool_call_id: "t1", tool_status: "completed" },
      },
      {
        name: "terminal tool_call_update failed",
        entry: sessionUpdate({
          sessionUpdate: "tool_call_update",
          toolCallId: "t1",
          status: "failed",
        }),
        severityText: "WARN",
        body: "tool call failed",
      },
      {
        name: "process_killed",
        entry: makeEntry("_posthog/process_killed", {
          pid: 4242,
          comm: "vitest",
          treeRssBytes: 12_884_901_888,
          memoryCurrentBytes: 14_602_888_806,
          memoryLimitBytes: 17_179_869_184,
          signal: "SIGTERM",
          at: "2026-01-01T00:00:00.000Z",
        }),
        severityText: "WARN",
        body: "process killed (vitest)",
        attrs: {
          event_type: "_posthog/process_killed",
          process_comm: "vitest",
          process_signal: "SIGTERM",
          process_tree_rss_bytes: 12_884_901_888,
          memory_current_bytes: 14_602_888_806,
          memory_limit_bytes: 17_179_869_184,
        },
      },
    ])("maps $name", ({ entry, severityText = "INFO", body, attrs = {} }) => {
      const mapped = mapNotificationToLogRecord(entry);

      expect(mapped).not.toBeNull();
      expect(mapped?.severityText).toBe(severityText);
      expect(mapped?.body).toBe(body);
      expect(mapped?.attributes).toMatchObject(attrs);
    });

    it.each([
      {
        name: "hook-rewritten input",
        status: "failed",
        meta: { claudeCode: { toolName: "Agent" } },
        text: "```\nPreToolUse hook returned updatedInput that failed schema validation: SECRET\n```",
        expected: {
          tool_name: "Agent",
          tool_failure_reason: "hook_rejected_input",
        },
      },
      {
        name: "permission denial on an MCP tool",
        status: "failed",
        meta: {
          claudeCode: {
            toolName: "mcp__acme__deploy",
            failureReason: "permission_denied",
          },
        },
        text: "User refused permission to run tool: SECRET",
        expected: {
          tool_name: "mcp",
          tool_failure_reason: "permission_denied",
        },
      },
      {
        name: "tool error that reads like a denial",
        status: "failed",
        meta: { posthog: { toolName: "Bash" } },
        text: "Permission denied: SECRET",
        expected: { tool_name: "Bash", tool_failure_reason: "tool_error" },
      },
      {
        name: "completed MCP tool",
        status: "completed",
        meta: {
          posthog: {
            toolName: "deploy",
            mcp: { server: "acme", tool: "deploy" },
          },
        },
        text: "```\nPermission denied: SECRET\n```",
        expected: { tool_name: "mcp", tool_failure_reason: undefined },
      },
    ])(
      "classifies a $name without exporting its text",
      ({ status, meta, text, expected }) => {
        const mapped = mapNotificationToLogRecord(
          sessionUpdate({
            sessionUpdate: "tool_call_update",
            toolCallId: "t1",
            status,
            content: [{ type: "content", content: { type: "text", text } }],
            _meta: meta,
          }),
        );

        expect(mapped?.attributes.tool_name).toBe(expected.tool_name);
        expect(mapped?.attributes.tool_failure_reason).toBe(
          expected.tool_failure_reason,
        );
        expect(
          JSON.stringify([mapped?.body, mapped?.attributes]),
        ).not.toContain("SECRET");
      },
    );

    // Content-bearing notifications must stay in the session log: exporting
    // them would ship customer prompts and repo content to the telemetry
    // project, and in-progress tool snapshots would multiply billed bytes.
    it.each([
      [
        "agent_message",
        sessionUpdate({
          sessionUpdate: "agent_message",
          content: { type: "text", text: "SECRET" },
        }),
      ],
      [
        "agent_message_chunk",
        sessionUpdate({
          sessionUpdate: "agent_message_chunk",
          content: { type: "text", text: "SECRET" },
        }),
      ],
      [
        "agent_thought_chunk",
        sessionUpdate({
          sessionUpdate: "agent_thought_chunk",
          content: { type: "text", text: "SECRET" },
        }),
      ],
      [
        "in-progress tool_call_update",
        sessionUpdate({
          sessionUpdate: "tool_call_update",
          toolCallId: "t1",
          status: "in_progress",
          rawInput: { command: "SECRET" },
        }),
      ],
      [
        "available_commands_update",
        sessionUpdate({
          sessionUpdate: "available_commands_update",
          availableCommands: [],
        }),
      ],
      [
        "user prompt request",
        makeEntry("session/prompt", {
          prompt: [{ type: "text", text: "SECRET" }],
        }),
      ],
      [
        "user_message",
        makeEntry("_posthog/user_message", { message: "SECRET" }),
      ],
      // Console lines are free-text agent-server diagnostics; some interpolate
      // content (e.g. the prompt preview logged on user_message handling).
      [
        "console with interpolated prompt preview",
        makeEntry("_posthog/console", {
          level: "debug",
          message: "Processing user message (detectedPrUrl=none): SECRET...",
        }),
      ],
      [
        "console error",
        makeEntry("_posthog/console", { level: "error", message: "SECRET" }),
      ],
      ["unknown extension method", makeEntry("_posthog/some_new_event", {})],
    ])("drops %s", (_name, entry) => {
      expect(mapNotificationToLogRecord(entry)).toBeNull();
    });

    // Run errors export provenance only: the raw message is free text that
    // can embed prompt or repo content (exception paths, provider errors).
    it("never exports the raw error message", () => {
      const mapped = mapNotificationToLogRecord(
        makeEntry("_posthog/error", {
          source: "agent_server_crash",
          error: "Agent server crashed: ENOENT open '/repos/acme/SECRET/.env'",
        }),
      );

      expect(mapped).not.toBeNull();
      expect(JSON.stringify([mapped?.body, mapped?.attributes])).not.toContain(
        "SECRET",
      );
    });

    it("never exports the killed process command line", () => {
      const mapped = mapNotificationToLogRecord(
        makeEntry("_posthog/process_killed", {
          pid: 4242,
          comm: "node",
          command: "node test.js --token=SECRET",
          treeRssBytes: 1,
          memoryCurrentBytes: 2,
          memoryLimitBytes: 3,
          signal: "SIGKILL",
        }),
      );

      expect(mapped).not.toBeNull();
      expect(JSON.stringify([mapped?.body, mapped?.attributes])).not.toContain(
        "SECRET",
      );
    });

    it("never exports initialization error detail", () => {
      const mapped = mapNotificationToLogRecord(
        makeEntry("_posthog/initialization_failed", {
          runtimeAdapter: "pi",
          errorDetail: "SECRET provider response",
        }),
      );

      expect(mapped).not.toBeNull();
      expect(JSON.stringify([mapped?.body, mapped?.attributes])).not.toContain(
        "SECRET",
      );
    });

    it("caps body length", () => {
      const mapped = mapNotificationToLogRecord(
        makeEntry("_posthog/progress", {
          group: "setup:run-1",
          step: "agent",
          status: "completed",
          label: "x".repeat(5000),
        }),
      );

      expect(mapped?.body.length).toBeLessThanOrEqual(2001);
    });
  });

  describe("logs export", () => {
    let telemetry: OtelRunTelemetry;

    beforeEach(() => {
      telemetry = new OtelRunTelemetry(
        {
          url: "https://us.i.posthog.com/i/v1/logs",
          token: "phc_test_key",
          flushIntervalMs: 100,
        },
        RESOURCE,
      );
    });

    afterEach(async () => {
      await telemetry.shutdown();
    });

    it("pins run identity as resource attributes so runs are filterable per user", async () => {
      telemetry.append(RUN_ID, makeEntry("_posthog/run_started", {}));

      await telemetry.flush();

      const record = exportedLogs()[0];
      expect(record.resource.attributes).toMatchObject({
        "service.name": "posthog-code-agent",
        "service.version": "1.2.3",
        run_id: RUN_ID,
        task_id: "task-123",
        team_id: "42",
        user_id: "7",
        distinct_id: "distinct-1",
        device_type: "cloud",
        adapter: "claude",
        run_mode: "background",
      });
      // Without a traces URL, no spans are built and logs carry no trace ids.
      expect(mockSpanExport).not.toHaveBeenCalled();
      expect(record.spanContext).toBeUndefined();
      expect(telemetry.getRunSpanContext()).toBeUndefined();
    });

    it("omits correlation context when the run span is sampled out", async () => {
      vi.stubEnv("OTEL_TRACES_SAMPLER", "always_off");
      const unsampled = new OtelRunTelemetry(
        {
          url: "https://us.i.posthog.com/i/v1/logs",
          token: "phc_test_key",
          tracesUrl: "https://us.i.posthog.com/i/v1/traces",
        },
        RESOURCE,
      );
      try {
        expect(unsampled.getRunSpanContext()).toBeUndefined();
        unsampled.append(RUN_ID, makeEntry("session/prompt", {}));
        await unsampled.shutdown();
        expect(mockSpanExport).not.toHaveBeenCalled();
      } finally {
        await unsampled.shutdown();
        vi.unstubAllEnvs();
      }
    });

    it("never exports tool arguments, titles, or output content", async () => {
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call",
          toolCallId: "t1",
          kind: "execute",
          status: "pending",
          title: "bash: cat .env",
          rawInput: { command: "cat .env" },
        }),
      );
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call_update",
          toolCallId: "t1",
          status: "completed",
          rawOutput: { stdout: "AWS_KEY=leaked" },
        }),
      );

      await telemetry.flush();

      const records = exportedLogs();
      expect(records).toHaveLength(2);
      const surface = JSON.stringify(
        records.map((record) => [record.body, record.attributes]),
      );
      expect(surface).not.toContain(".env");
      expect(surface).not.toContain("leaked");
    });

    it("ignores entries for other sessions", async () => {
      telemetry.append("other-run", makeEntry("_posthog/run_started", {}));

      await telemetry.flush();

      expect(mockLogExport).not.toHaveBeenCalled();
    });

    it("swallows malformed entries instead of throwing", () => {
      const junk = {
        type: "notification",
        timestamp: "not-a-date",
        notification: { jsonrpc: "2.0", method: 123 },
      } as unknown as StoredNotification;

      expect(() => telemetry.append(RUN_ID, junk)).not.toThrow();
    });
  });

  describe("trace export", () => {
    let telemetry: OtelRunTelemetry;

    beforeEach(() => {
      vi.stubEnv("OTEL_TRACES_SAMPLER", "always_on");
      telemetry = new OtelRunTelemetry(
        {
          url: "https://us.i.posthog.com/i/v1/logs",
          token: "phc_test_key",
          tracesUrl: "https://us.i.posthog.com/i/v1/traces",
          flushIntervalMs: 100,
        },
        RESOURCE,
      );
    });

    afterEach(async () => {
      await telemetry.shutdown();
      vi.unstubAllEnvs();
    });

    function driveSuccessfulRun(): void {
      telemetry.append(RUN_ID, makeEntry("_posthog/run_started", {}));
      telemetry.append(
        RUN_ID,
        makeEntry("session/prompt", {
          prompt: [{ type: "text", text: "SECRET" }],
        }),
      );
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call",
          toolCallId: "t1",
          kind: "execute",
          status: "pending",
          title: "bash: cat .env",
        }),
      );
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call_update",
          toolCallId: "t1",
          status: "completed",
        }),
      );
      telemetry.append(
        RUN_ID,
        makeEntry("_posthog/usage_update", {
          used: { inputTokens: 10, outputTokens: 5 },
          cost: 0.1,
        }),
      );
      telemetry.append(
        RUN_ID,
        makeEntry("_posthog/turn_complete", { stopReason: "end_turn" }),
      );
      // Deliberately no task_complete: production never emits it (the
      // terminal "completed" status is decided outside the sandbox), so the
      // root span's OK must come from the clean end_turn above.
    }

    it("builds a run trace: root span, turn span, tool span", async () => {
      const runContext = telemetry.getRunSpanContext();
      driveSuccessfulRun();
      expect(telemetry.getRunSpanContext()).toEqual(runContext);

      await telemetry.shutdown();
      expect(telemetry.getRunSpanContext()).toBeUndefined();

      const root = spanByName("task_run");
      const turn = spanByName("turn");
      const tool = spanByName("tool_call:execute");

      expect(root.kind).toBe(SpanKind.SERVER);
      expect(runContext).toEqual(root.spanContext());
      expect(root.parentSpanContext).toBeUndefined();
      expect(turn.parentSpanContext?.spanId).toBe(root.spanContext().spanId);
      expect(tool.parentSpanContext?.spanId).toBe(turn.spanContext().spanId);

      const traceId = root.spanContext().traceId;
      expect(traceId).toBe(RUN_ID.replaceAll("-", ""));
      expect(turn.spanContext().traceId).toBe(traceId);
      expect(tool.spanContext().traceId).toBe(traceId);

      expect(root.status.code).toBe(SpanStatusCode.OK);
      expect(turn.status.code).toBe(SpanStatusCode.OK);
      expect(tool.status.code).toBe(SpanStatusCode.OK);

      expect(turn.attributes).toMatchObject({
        turn_index: 1,
        stop_reason: "end_turn",
        tokens_input: 10,
        tokens_output: 5,
        cost_usd: 0.1,
      });
      expect(tool.attributes).toMatchObject({
        tool_kind: "execute",
        tool_call_id: "t1",
        tool_status: "completed",
      });

      // Same allowlist stance as logs: no prompt or tool content on spans.
      const surface = JSON.stringify(
        exportedSpans().map((span) => [span.name, span.attributes]),
      );
      expect(surface).not.toContain("SECRET");
      expect(surface).not.toContain(".env");
    });

    it("counts wiki pages read by tools, shell commands and MCP, and exports no path", async () => {
      await telemetry.shutdown();
      mockSpanExport.mockClear();
      const wiki = mkdtempSync(join(tmpdir(), "context-wiki-"));
      try {
        vi.stubEnv("POSTHOG_CONTEXT_LAYER_PATH", `${wiki}/`);
        telemetry = new OtelRunTelemetry(
          {
            url: "https://us.i.posthog.com/i/v1/logs",
            token: "phc_test_key",
            tracesUrl: "https://us.i.posthog.com/i/v1/traces",
            flushIntervalMs: 100,
          },
          RESOURCE,
        );
        telemetry.append(RUN_ID, makeEntry("session/prompt", { prompt: [] }));
        const tool = (
          toolCallId: string,
          kind: string,
          status: string,
          start: string[],
          update: string[],
          extra: Record<string, unknown> = {},
        ): void => {
          telemetry.append(
            RUN_ID,
            sessionUpdate({
              sessionUpdate: "tool_call",
              toolCallId,
              kind,
              status: "pending",
              locations: start.map((path) => ({ path })),
              ...extra,
            }),
          );
          telemetry.append(
            RUN_ID,
            sessionUpdate({
              sessionUpdate: "tool_call_update",
              toolCallId,
              status,
              locations: update.map((path) => ({ path })),
            }),
          );
        };
        tool(
          "read",
          "read",
          "completed",
          [`${wiki}/areas/secret-acquisition.md`, `${wiki}/AGENTS.md`],
          [
            `${wiki}/projects/1/spaces/growth.md`,
            `${wiki}/index.md`,
            `${wiki}/../repos/app/notes.md`,
          ],
        );
        tool("failed", "read", "failed", [`${wiki}/areas/missing.md`], []);
        tool("edit", "edit", "completed", [`${wiki}/decisions/d.md`], []);
        tool("claude-shell", "execute", "completed", [], [], {
          rawInput: {
            command: `sed -n 1,40p ${wiki}/decisions/pricing.md | head && cat ${wiki}/index.md`,
          },
        });
        tool("codex-shell", "execute", "completed", [], [], {
          title: `cat ${wiki}/org/mission.md`,
        });
        tool("mcp", "other", "completed", [], [], {
          _meta: { claudeCode: { toolName: "mcp__posthog__exec" } },
          rawInput: {
            command:
              'call task-context-wiki-page-retrieve --json {"path": "projects/2/slack-channels/C0123ABCD.md"} --confirm',
          },
        });
        tool("other-server-exec", "other", "completed", [], [], {
          _meta: { claudeCode: { toolName: "mcp__acme__exec" } },
          rawInput: {
            command:
              'call task-context-wiki-page-retrieve {"path": "org/mission.md"}',
          },
        });
        tool("project-folder", "other", "completed", [], [], {
          _meta: { claudeCode: { toolName: "mcp__posthog__exec" } },
          rawInput: {
            command:
              'call task-context-wiki-page-retrieve {"path": "projects/2/customer-merger/plan.md"}',
          },
        });
        await telemetry.shutdown();

        const byId = (id: string) =>
          exportedSpans().find((span) => span.attributes.tool_call_id === id)
            ?.attributes;
        expect(byId("read")).toMatchObject({
          context_wiki_page_reads: 2,
          context_wiki_page_kinds: "areas,spaces",
        });
        expect(byId("failed")).not.toHaveProperty("context_wiki_page_reads");
        expect(byId("edit")).not.toHaveProperty("context_wiki_page_reads");
        expect(byId("claude-shell")).toMatchObject({
          context_wiki_page_reads: 1,
          context_wiki_page_kinds: "decisions",
        });
        expect(byId("codex-shell")).toMatchObject({
          context_wiki_page_reads: 1,
          context_wiki_page_kinds: "org",
        });
        expect(byId("mcp")).toMatchObject({
          context_wiki_page_reads: 1,
          context_wiki_page_kinds: "slack-channels",
        });
        expect(byId("other-server-exec")).not.toHaveProperty(
          "context_wiki_page_reads",
        );
        expect(byId("project-folder")).toMatchObject({
          context_wiki_page_reads: 1,
          context_wiki_page_kinds: "project",
        });
        const surface = JSON.stringify(
          exportedSpans().map((span) => span.attributes),
        );
        expect(surface).not.toContain("secret-acquisition");
        expect(surface).not.toContain("growth");
        expect(surface).not.toContain("pricing");
        expect(surface).not.toContain("C0123ABCD");
        expect(surface).not.toContain("customer-merger");
      } finally {
        rmSync(wiki, { recursive: true, force: true });
      }
    });

    it("keeps correlation context attached to its run during concurrent turns", async () => {
      const otherRunId = "run-other";
      const other = new OtelRunTelemetry(
        {
          url: "https://us.i.posthog.com/i/v1/logs",
          token: "phc_test_key",
          tracesUrl: "https://us.i.posthog.com/i/v1/traces",
        },
        { ...RESOURCE, runId: otherRunId },
      );
      try {
        const runContext = telemetry.getRunSpanContext();
        const otherContext = other.getRunSpanContext();
        expect(runContext?.traceId).not.toBe(otherContext?.traceId);
        telemetry.append(RUN_ID, makeEntry("session/prompt", {}));
        other.append(otherRunId, makeEntry("session/prompt", {}));
        telemetry.append(
          RUN_ID,
          makeEntry("_posthog/turn_complete", { stopReason: "end_turn" }),
        );
        telemetry.append(RUN_ID, makeEntry("session/prompt", {}));
        expect(telemetry.getRunSpanContext()).toEqual(runContext);
        expect(other.getRunSpanContext()).toEqual(otherContext);

        await Promise.all([telemetry.shutdown(), other.shutdown()]);

        for (const [runId, context] of [
          [RUN_ID, runContext],
          [otherRunId, otherContext],
        ] as const) {
          expect(context).toBeDefined();
          const runSpans = exportedSpans().filter(
            (span) => span.resource.attributes.run_id === runId,
          );
          expect(
            runSpans.find((span) => span.name === "task_run")?.spanContext(),
          ).toEqual(context);
          expect(
            runSpans.every(
              (span) => span.spanContext().traceId === context?.traceId,
            ),
          ).toBe(true);
        }
      } finally {
        await Promise.all([telemetry.shutdown(), other.shutdown()]);
      }
    });

    it("does not leave root OK when a later turn ends non-clean", async () => {
      driveSuccessfulRun();
      // Second turn gets cancelled: the latest outcome wins, so the earlier
      // clean turn must not leave the run marked OK.
      telemetry.append(
        RUN_ID,
        makeEntry("session/prompt", {
          prompt: [{ type: "text", text: "again" }],
        }),
      );
      telemetry.append(
        RUN_ID,
        makeEntry("_posthog/turn_complete", { stopReason: "cancelled" }),
      );

      await telemetry.shutdown();

      expect(spanByName("task_run").status.code).toBe(SpanStatusCode.UNSET);
      expect(exportedSpans().filter((s) => s.name === "turn")).toHaveLength(2);
    });

    it("stamps log records with the span they belong to", async () => {
      driveSuccessfulRun();

      await telemetry.shutdown();

      const root = spanByName("task_run");
      const tool = spanByName("tool_call:execute");
      const logs = exportedLogs();

      const runStartedLog = logs.find((log) => log.body === "run started");
      const toolStartedLog = logs.find((log) =>
        log.body.startsWith("tool call started"),
      );
      expect(runStartedLog?.spanContext?.spanId).toBe(
        root.spanContext().spanId,
      );
      expect(toolStartedLog?.spanContext?.spanId).toBe(
        tool.spanContext().spanId,
      );
      for (const log of logs) {
        expect(log.spanContext?.traceId).toBe(root.spanContext().traceId);
      }
    });

    it("marks failed tools, interrupted tools, errored turns, and the errored run", async () => {
      telemetry.append(RUN_ID, makeEntry("session/prompt", {}));
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call",
          toolCallId: "t1",
          kind: "execute",
          _meta: { claudeCode: { toolName: "Agent" } },
        }),
      );
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call_update",
          toolCallId: "t1",
          status: "failed",
          content: [
            {
              type: "content",
              content: {
                type: "text",
                text: "```\nhook returned updatedInput that failed schema validation: SECRET\n```",
              },
            },
          ],
          _meta: { claudeCode: { toolName: "Agent" } },
        }),
      );
      // Still open when the run error below lands.
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call",
          toolCallId: "t2",
          kind: "fetch",
        }),
      );
      telemetry.append(
        RUN_ID,
        makeEntry("_posthog/error", {
          source: "agent_server",
          stopReason: "error",
          error: "gateway exploded reading SECRET",
        }),
      );
      // A turn completion arriving after the error must not flip the run
      // back to OK.
      telemetry.append(
        RUN_ID,
        makeEntry("_posthog/turn_complete", { stopReason: "end_turn" }),
      );

      await telemetry.shutdown();

      const failed = spanByName("tool_call:execute");
      expect(failed.status.code).toBe(SpanStatusCode.ERROR);
      expect(failed.attributes).toMatchObject({
        tool_name: "Agent",
        tool_failure_reason: "hook_rejected_input",
      });
      const interrupted = spanByName("tool_call:fetch");
      expect(interrupted.status.code).toBe(SpanStatusCode.ERROR);
      expect(interrupted.attributes).toMatchObject({
        tool_status: "interrupted",
      });
      const turn = spanByName("turn");
      expect(turn.status.code).toBe(SpanStatusCode.ERROR);
      expect(turn.attributes).toMatchObject({ stop_reason: "error" });
      const root = spanByName("task_run");
      expect(root.status.code).toBe(SpanStatusCode.ERROR);
      expect(root.attributes).toMatchObject({ error_source: "agent_server" });
      // The raw error message is free text; it must not reach span status
      // messages or attributes.
      const surface = JSON.stringify(
        exportedSpans().map((span) => [
          span.name,
          span.attributes,
          span.status,
        ]),
      );
      expect(surface).not.toContain("SECRET");
    });

    it("makes a concurrent shutdown wait for the same flush", async () => {
      const order: string[] = [];
      mockLogShutdown.mockImplementationOnce(async () => {
        await new Promise((resolve) => setTimeout(resolve, 10));
        order.push("flushed");
      });

      await Promise.all([
        telemetry.shutdown().then(() => order.push("first")),
        telemetry.shutdown().then(() => order.push("second")),
      ]);

      expect(mockLogShutdown).toHaveBeenCalledOnce();
      expect(order[0]).toBe("flushed");
      expect(order).toContain("second");
    });

    it("shuts down logs even when the traces endpoint fails", async () => {
      mockSpanShutdown.mockRejectedValueOnce(new Error("traces endpoint down"));
      telemetry.append(RUN_ID, makeEntry("_posthog/run_started", {}));

      await expect(telemetry.shutdown()).resolves.toBeUndefined();

      expect(mockLogShutdown).toHaveBeenCalled();
      expect(exportedLogs().map((log) => log.body)).toContain("run started");
    });

    it("exports open spans on shutdown even without terminal events", async () => {
      telemetry.append(RUN_ID, makeEntry("session/prompt", {}));
      telemetry.append(
        RUN_ID,
        sessionUpdate({
          sessionUpdate: "tool_call",
          toolCallId: "t1",
          kind: "read",
        }),
      );

      await telemetry.shutdown();

      expect(
        exportedSpans()
          .map((span) => span.name)
          .sort(),
      ).toEqual(["task_run", "tool_call:read", "turn"]);
      expect(spanByName("tool_call:read").attributes).toMatchObject({
        tool_status: "unterminated",
      });
    });

    it.each([
      {
        status: "completed",
        code: SpanStatusCode.OK,
        failureReason: undefined,
        meta: undefined,
      },
      {
        status: "failed",
        code: SpanStatusCode.ERROR,
        failureReason: "permission_denied",
        meta: {
          claudeCode: { toolName: "Read", failureReason: "permission_denied" },
        },
      },
    ])(
      "settles a tool call that arrives already $status",
      async ({ status, code, failureReason, meta }) => {
        telemetry.append(RUN_ID, makeEntry("session/prompt", {}));
        // A memory recall emits one tool_call and never updates it again.
        telemetry.append(
          RUN_ID,
          sessionUpdate({
            sessionUpdate: "tool_call",
            toolCallId: "t1",
            kind: "read",
            status,
            content: [
              {
                type: "content",
                content: {
                  type: "text",
                  text: "User refused permission to run tool: SECRET",
                },
              },
            ],
            _meta: meta,
          }),
        );
        telemetry.append(
          RUN_ID,
          makeEntry("_posthog/turn_complete", { stopReason: "end_turn" }),
        );

        await telemetry.shutdown();

        const tool = spanByName("tool_call:read");
        expect(tool.status.code).toBe(code);
        expect(tool.attributes).toMatchObject({ tool_status: status });
        expect(tool.attributes.tool_failure_reason).toBe(failureReason);
        expect(JSON.stringify(tool.attributes)).not.toContain("SECRET");
      },
    );
  });
});
