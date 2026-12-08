import { randomUUID } from "node:crypto";
import { rm } from "node:fs/promises";
import { basename, dirname, join } from "node:path";
import type {
  AgentSideConnection,
  ForkSessionRequest,
  ForkSessionResponse,
  InitializeRequest,
  InitializeResponse,
  ListSessionsRequest,
  ListSessionsResponse,
  LoadSessionRequest,
  LoadSessionResponse,
  McpServer,
  NewSessionRequest,
  NewSessionResponse,
  PromptRequest,
  PromptResponse,
  RequestPermissionResponse,
  ResumeSessionRequest,
  ResumeSessionResponse,
  SessionNotification,
  SetSessionConfigOptionRequest,
  SetSessionConfigOptionResponse,
  StopReason,
} from "@agentclientprotocol/sdk";
import { RequestError } from "@agentclientprotocol/sdk";
import {
  classifyGatewayLimitError,
  mcpToolKey,
  posthogToolMeta,
  serializeError,
} from "@posthog/agent-contracts";
import {
  buildContextWikiInstructions,
  type ContextWikiEnv,
  resolveContextWikiPath,
} from "@posthog/harness/extensions/context-wiki";
import { LOCAL_TOOLS_MCP_NAME } from "@posthog/harness/extensions/local-tools";
import {
  extractPostHogSubTool,
  isPostHogExecDescriptor,
  matchesPostHogExecPermission,
  resolvePostHogExecPermissionRegex,
} from "@posthog/harness/extensions/posthog-mcp-policy";
import {
  isMethod,
  type NativeGoalState,
  POSTHOG_METHODS,
  POSTHOG_NOTIFICATIONS,
  steerDeclined,
} from "../../acp-extensions";
import type { ModelInfo } from "../../gateway-models";
import { DEFAULT_CODEX_MODEL } from "../../gateway-models";
import { isTaskRunSandbox } from "../../server/memory-watchdog";
import type { ProcessSpawnedCallback } from "../../types";
import { ALLOW_BYPASS } from "../../utils/common";
import { Logger } from "../../utils/logger";
import {
  nodeReadableToWebReadable,
  nodeWritableToWebWritable,
} from "../../utils/streams";
import { BaseAcpAgent, type BaseSettingsManager } from "../base-acp-agent";
import {
  type ContextBreakdownBaseline,
  emptyBaseline,
  estimateTokens,
} from "../claude/context-breakdown";
import {
  agentErrorRetryAfterMs,
  classifyAgentError,
  isRejectedReasoningItemError,
  isRetryableUpstreamErrorClassification,
  rejectedRequestMessage,
  sanitizeAgentErrorCause,
} from "../error-classification";
import { isLocalSkillCommandChunk } from "../local-skill";
import { visiblePromptBlocks } from "../prompt-blocks";
import { resolveSpokenNarration } from "../session-meta";
import {
  AppServerClient,
  type AppServerClientHandlers,
  type AppServerRpc,
} from "./app-server-client";
import {
  cancelReason,
  handleServerRequest,
  networkApprovalOptions,
} from "./approvals";
import {
  buildSdkSessionParams,
  buildTurnCompleteParams,
  buildUsageBreakdownParams,
} from "./ext-notifications";
import { type CodexUserInput, toCodexInput } from "./input";
import { buildLocalToolsServer, type LocalToolsMeta } from "./local-tools-mcp";
import {
  type AppServerItem,
  changePaths,
  diffContent,
  mapAppServerNotification,
  mapHistoryItem,
} from "./mapping";
import { toCodexMcpServers } from "./mcp-config";
import { McpManager } from "./mcp-manager";
import { getMemoryKillHookTrust } from "./memory-kill-hook";
import {
  APP_SERVER_METHODS,
  APP_SERVER_NOTIFICATIONS,
  APP_SERVER_REQUESTS,
  CODEX_CLIENT_INFO,
} from "./protocol";
import { writeRolloutWithoutReasoning } from "./rollout-copy";
import {
  type CodexSandboxPolicy,
  type RawModel,
  SessionConfigState,
} from "./session-config";
import {
  type ChatgptAuthTokens,
  type CodexAppServerProcess,
  type CodexAppServerProcessOptions,
  spawnCodexAppServerProcess,
  TOOL_ONLY_APPROVAL_POLICY,
  TOOL_ONLY_SANDBOX_POLICY,
} from "./spawn";
import {
  parseStructuredOutput,
  stripSyntheticNulls,
  toStrictOutputSchema,
} from "./structured-output";
import {
  recordCodexSessionThread,
  resolveCodexSessionThread,
} from "./thread-state";
import { TurnController } from "./turn-controller";
import { mergeUsage, UsageTracker } from "./usage-tracker";

const CYBER_POLICY_ERROR_MESSAGE =
  "This request was blocked because it may pose a cybersecurity risk. Revise the request and try again.";
const POLICY_ERROR_MESSAGE =
  "This request was blocked by a safety policy. Revise the request and try again.";
const GENERIC_FATAL_ERROR_MESSAGE =
  "The agent stopped before completing this request. Please try again.";
/** Keeps an excessively long upstream payload out of the chat bubble. */
const MAX_FATAL_CAUSE_LENGTH = 400;

const REJECTED_REASONING_FORK_DEADLINE_MS = 120_000;

const REJECTED_REASONING_CONTINUATION =
  "The previous request failed because the provider rejected a stored reasoning item. Continue from where you left off. Do not repeat work that already completed.";

/**
 * Frame an unclassified fatal error for the reader, keeping the upstream cause.
 *
 * Without the cause every unclassified failure looks the same to the user.
 */
function describeFatalError(upstream: string): string {
  const cause = upstream.trim();
  if (!cause) return GENERIC_FATAL_ERROR_MESSAGE;
  const shown =
    cause.length > MAX_FATAL_CAUSE_LENGTH
      ? `${cause.slice(0, MAX_FATAL_CAUSE_LENGTH)}...`
      : cause;
  return `The agent stopped before completing this request: ${shown}`;
}

type ApprovalRequestDetail = {
  itemId?: string;
  command?: string;
  changes?: AppServerItem["changes"];
  availableDecisions?: unknown[];
  reason?: string | null;
  grantRoot?: string | null;
  networkApprovalContext?: unknown;
  additionalPermissions?: unknown;
  proposedNetworkPolicyAmendments?: unknown[] | null;
};

export function shouldAutoAcceptLocalApproval(input: {
  environment?: "local" | "cloud";
  mode: string;
  sandboxPolicy?: CodexSandboxPolicy;
  method: string;
  detail: ApprovalRequestDetail;
  hasMcpToolCall: boolean;
}): boolean {
  if (
    input.environment !== "local" ||
    input.mode !== "auto" ||
    input.sandboxPolicy?.type !== "workspaceWrite" ||
    input.hasMcpToolCall ||
    input.detail.reason
  ) {
    return false;
  }
  if (input.method === APP_SERVER_REQUESTS.FILE_CHANGE_APPROVAL) {
    return !input.detail.grantRoot;
  }
  if (input.method !== APP_SERVER_REQUESTS.COMMAND_APPROVAL) {
    return false;
  }
  return (
    input.detail.networkApprovalContext == null &&
    input.detail.additionalPermissions == null &&
    !input.detail.proposedNetworkPolicyAmendments?.length
  );
}

type AppServerSessionMeta = {
  // The host sends either a plain string or the Claude-style `{ append }` form.
  systemPrompt?: string | { append?: string };
  jsonSchema?: Record<string, unknown> | null;
  permissionMode?: string;
  taskRunId?: string;
  taskId?: string;
  persistence?: { taskId?: string };
  environment?: "local" | "cloud";
  mode?: string;
  channelMode?: boolean;
  spokenNarration?: boolean;
  baseBranch?: string;
  finishTool?: boolean;
  finishReportRequired?: boolean;
  reportActivityTool?: boolean;
  posthogExecPermissionRegex?: string;
  nativeGoal?: NativeGoalState;
};

/** The subset of codex's `Thread` the adapter reads: id + persisted `turns` for history replay. */
type AppServerThread = {
  id?: string;
  path?: string | null;
  turns?: Array<{ items?: Parameters<typeof mapHistoryItem>[1][] }>;
};

type ThreadGoal = {
  objective: string;
  status: NativeGoalState["status"];
  tokenBudget?: number | null;
  tokensUsed?: number;
};

function forkGoalAllowance(
  goal: ThreadGoal,
): Pick<ThreadGoal, "status" | "tokenBudget"> {
  if (typeof goal.tokenBudget !== "number") return { status: goal.status };
  return {
    status: goal.status,
    tokenBudget: goal.tokenBudget - (goal.tokensUsed ?? 0),
  };
}

function isExhausted(goal: ThreadGoal): boolean {
  return (
    typeof goal.tokenBudget === "number" &&
    goal.tokenBudget - (goal.tokensUsed ?? 0) <= 0
  );
}

type GoalCommand =
  | { kind: "get" }
  | { kind: "clear" }
  | { kind: "pause" }
  | { kind: "resume" }
  | { kind: "set"; objective: string };

const MAX_PLAN_PROPOSAL_CHARS = 100_000;

type CodexSkill = {
  name?: string;
  description?: string;
  enabled?: boolean;
};

const GOAL_COMMAND = {
  name: "goal",
  description: "Set or view the goal for a long-running task",
  input: { hint: "[<objective>|clear|pause|resume]" },
};

const COMPACT_COMMAND = {
  name: "compact",
  description: "Compact the conversation context",
};

const COMPACT_BUSY_MESSAGE =
  "\n\nCouldn't compact while the agent is working. Run /compact again when this turn ends.";

function visiblePromptText(prompt: PromptRequest["prompt"]): string | null {
  const visible = visiblePromptBlocks(prompt);
  if (visible.some((block) => block.type !== "text")) return null;
  return visible
    .map((block) => (block.type === "text" ? block.text : ""))
    .join("\n")
    .trim();
}

function isCompactCommand(prompt: PromptRequest["prompt"]): boolean {
  const text = visiblePromptText(prompt);
  return text !== null && /^\/compact(?:\s|$)/.test(text);
}

function parseGoalCommand(prompt: PromptRequest["prompt"]): GoalCommand | null {
  const text = visiblePromptText(prompt);
  if (text === null) return null;
  const match = text.match(/^\/goal(?:\s+([\s\S]*))?$/);
  if (!match) return null;
  const argument = match[1]?.trim();
  if (!argument) return { kind: "get" };
  switch (argument.toLowerCase()) {
    case "clear":
      return { kind: "clear" };
    case "pause":
      return { kind: "pause" };
    case "resume":
      return { kind: "resume" };
    default:
      return { kind: "set", objective: argument };
  }
}

function mergePromptResponses(
  left: PromptResponse,
  right: PromptResponse,
): PromptResponse {
  return {
    ...right,
    usage: mergeUsage(left.usage ?? undefined, right.usage ?? undefined),
  };
}

// The native app-server owns its config; BaseAcpAgent only calls dispose() on this.
class NoopSettingsManager implements BaseSettingsManager {
  constructor(private cwd: string) {}
  dispose(): void {}
  getCwd(): string {
    return this.cwd;
  }
  async setCwd(cwd: string): Promise<void> {
    this.cwd = cwd;
  }
  async initialize(): Promise<void> {}
}

export interface CodexAppServerAgentOptions {
  processOptions: CodexAppServerProcessOptions;
  model?: string;
  reasoningEffort?: string;
  serviceTier?: string;
  gatewayModels?: ReadonlyArray<ModelInfo>;
  processCallbacks?: ProcessSpawnedCallback;
  logger?: Logger;
  onStructuredOutput?: (output: Record<string, unknown>) => Promise<void>;
  chatgptAuthTokens?: ChatgptAuthTokens;
  refreshChatgptAuthTokens?: () => Promise<ChatgptAuthTokens>;
  /** Test seam: build the JSON-RPC client (defaults to spawning the process). */
  rpcFactory?: (handlers: AppServerClientHandlers) => AppServerRpc;
}

/**
 * ACP Agent backed by the native Codex `app-server` JSON-RPC protocol,
 * presenting the ACP surface PostHog expects.
 */
export class CodexAppServerAgent extends BaseAcpAgent {
  readonly adapterName = "codex";
  private readonly rpc: AppServerRpc;
  private readonly proc?: CodexAppServerProcess;
  private readonly config: SessionConfigState;
  private readonly onStructuredOutput?: (
    output: Record<string, unknown>,
  ) => Promise<void>;
  /**
   * OpenAI service tier sent on thread setup. Codex validates it against the
   * model catalogue and sends the request untiered when the model doesn't
   * advertise it, so an unsupported tier degrades rather than failing.
   */
  private readonly serviceTier?: string;
  /** Codex-specific guidance injected at spawn time; replayed per-thread. */
  private readonly developerInstructions?: string;
  private readonly contextWiki?: ContextWikiEnv;
  private readonly gatewayConfigured: boolean;
  private readonly chatgptAuthTokens?: ChatgptAuthTokens;
  private readonly refreshChatgptAuthTokens?: () => Promise<ChatgptAuthTokens>;
  private chatgptAuthRefreshFailure?: string;
  private threadId?: string;
  /** JSON schema constraining the final message; set per session via `_meta`. */
  private jsonSchema?: Record<string, unknown>;
  /** Final assistant message text for the in-flight turn (structured output). */
  private lastAgentMessage = "";
  /**
   * Newest upstream error for the in-flight turn, retried ones included, bound to
   * its turn id so a steer that rotates the id cannot borrow the wrong cause.
   */
  private lastTurnError?: { turnId?: string; message: string };
  /** True between a contextCompaction item's start and its boundary (dedupes the boundary). */
  private compactionActive = false;
  /** Maps the host's taskRunId to this session, replayed for cloud notifications. */
  private taskRunId?: string;
  /** Deployment environment; on "cloud" a non-danger sandbox would panic, so we skip the override. */
  private environment?: "local" | "cloud";
  /** Gates PostHog exec sub-tools; set per session, defaults to the destructive-verbs regex. */
  private posthogExecPermissionRegex =
    resolvePostHogExecPermissionRegex(undefined);
  private readonly commandOutputs = new Map<string, string>();
  private readonly subagentParents = new Map<string, string>();
  private readonly pendingSubagentNotifications = new Map<
    string,
    SessionNotification[]
  >();
  /** Extra writable roots for this session, folded into workspaceWrite sandbox turns. */
  private additionalDirectories?: string[];
  private readonly toolOnly: boolean;
  /** The session workspace stays writable when extra roots are applied per turn. */
  private workspaceDirectory?: string;
  private threadSetup?: {
    meta?: AppServerSessionMeta;
    developerInstructions?: string;
  };
  private threadPath?: string;
  private threadConfig?: Record<string, unknown>;
  private rejectedReasoningTurn?: "armed" | "rejected" | "cancelled";
  private reasoningFork?: { cancel: () => void; signal: AbortSignal };
  private readonly codexHome?: string;
  /** The in-flight turn's <proposed_plan>, streamed or completed (drives the implement handoff). */
  private planProposal?: { itemId: string; text: string };
  /** Structured plan tool call already emitted while the proposal streams. */
  private streamedPlanToolCallId?: string;
  /** Idle signal deferred while the plan handoff keeps this prompt busy. */
  private deferredTurnComplete?: { usage: PromptResponse["usage"] };
  /** Settles the pending plan-approval race on cancel/close/preempting prompt. */
  private planHandoffCancel?: () => void;
  private readonly mcp = new McpManager();
  private readonly turns = new TurnController();
  private readonly usage = new UsageTracker();
  /** True after the current turn completes a tool that can have side effects. */
  private turnMadeProgress = false;
  /** Pause/clear can race a goal continuation already queued by app-server. */
  private cancelNextGoalTurn = false;
  private goalRevision = 0;
  private goalChanges: Promise<unknown> = Promise.resolve();
  private mcpRefreshes = 0;
  private threadSetups = 0;
  private mcpRefreshing = false;
  /** Native goal ticks start outside prompt(), so TurnController does not own them. */
  private nativeGoalTurnId?: string;
  private steering = false;

  constructor(
    client: AgentSideConnection,
    options: CodexAppServerAgentOptions,
  ) {
    super(client);
    this.logger =
      options.logger ??
      new Logger({ debug: true, prefix: "[CodexAppServerAgent]" });
    this.config = new SessionConfigState(
      options.model ?? DEFAULT_CODEX_MODEL,
      options.reasoningEffort,
      options.gatewayModels,
    );
    this.onStructuredOutput = options.onStructuredOutput;
    this.serviceTier = options.serviceTier;
    this.developerInstructions = options.processOptions.developerInstructions;
    this.contextWiki = options.processOptions.contextWiki;
    this.gatewayConfigured = Boolean(options.processOptions.apiBaseUrl);
    this.toolOnly = options.processOptions.toolOnly === true;
    this.codexHome = options.processOptions.useMachineAuth
      ? undefined
      : options.processOptions.codexHome;
    this.chatgptAuthTokens = options.chatgptAuthTokens;
    this.refreshChatgptAuthTokens = options.refreshChatgptAuthTokens;

    const handlers: AppServerClientHandlers = {
      logger: this.logger,
      onNotification: (method, params) =>
        this.handleNotification(method, params),
      onRequest: (method, params) => this.handleApproval(method, params),
      onClose: () => this.handleServerClosed(),
    };

    if (options.rpcFactory) {
      this.rpc = options.rpcFactory(handlers);
    } else {
      this.proc = spawnCodexAppServerProcess({
        ...options.processOptions,
        logger: this.logger,
        processCallbacks: options.processCallbacks,
      });
      this.rpc = new AppServerClient(
        {
          readable: nodeReadableToWebReadable(this.proc.stdout),
          writable: nodeWritableToWebWritable(this.proc.stdin),
        },
        handlers,
      );
    }

    this.session = {
      abortController: new AbortController(),
      settingsManager: new NoopSettingsManager(
        options.processOptions.cwd ?? process.cwd(),
      ),
      notificationHistory: [],
      cancelled: false,
    };
  }

  async initialize(request: InitializeRequest): Promise<InitializeResponse> {
    await this.rpc.request(APP_SERVER_METHODS.INITIALIZE, {
      clientInfo: CODEX_CLIENT_INFO,
      // Opt into codex's experimental API so experimental turn/start fields are honored.
      capabilities: { experimentalApi: true, requestAttestation: false },
    });
    this.rpc.notify(APP_SERVER_NOTIFICATIONS.INITIALIZED, {});
    await this.loginWithChatgptAuthTokens();
    return {
      protocolVersion: request.protocolVersion,
      agentCapabilities: {
        promptCapabilities: {
          image: true,
          embeddedContext: true,
        },
        // Only http: we don't claim SSE rather than mistranslate it into the http shape.
        mcpCapabilities: {
          http: true,
        },
        loadSession: true,
        sessionCapabilities: {
          list: {},
          fork: {},
          resume: {},
          additionalDirectories: {},
        },
        _meta: {
          posthog: {
            resumeSession: true,
            steering: "native",
          },
        },
      },
      agentInfo: {
        name: "codex",
        title: "Codex (app-server)",
        version: "0.1.0",
      },
      authMethods: [],
    };
  }

  async newSession(params: NewSessionRequest): Promise<NewSessionResponse> {
    const { threadId } = await this.setupThreadWithDiagnostics(
      APP_SERVER_METHODS.THREAD_START,
      {
        cwd: params.cwd,
        mcpServers: params.mcpServers,
        meta: params._meta as AppServerSessionMeta | undefined,
        additionalDirectories: params.additionalDirectories ?? undefined,
      },
    );
    return { sessionId: threadId, configOptions: this.config.options };
  }

  async resumeSession(
    params: ResumeSessionRequest,
  ): Promise<ResumeSessionResponse> {
    await this.setupThreadWithDiagnostics(APP_SERVER_METHODS.THREAD_RESUME, {
      cwd: params.cwd,
      mcpServers: params.mcpServers,
      meta: params._meta as AppServerSessionMeta | undefined,
      threadId: params.sessionId,
      additionalDirectories: params.additionalDirectories ?? undefined,
    });
    return { configOptions: this.config.options };
  }

  /** Re-attach to an existing thread without starting a turn: resume it, then replay the transcript. */
  async loadSession(params: LoadSessionRequest): Promise<LoadSessionResponse> {
    const { thread } = await this.setupThreadWithDiagnostics(
      APP_SERVER_METHODS.THREAD_RESUME,
      {
        cwd: params.cwd,
        mcpServers: params.mcpServers,
        meta: params._meta as AppServerSessionMeta | undefined,
        threadId: params.sessionId,
        additionalDirectories: params.additionalDirectories ?? undefined,
      },
    );
    this.replayHistory(thread);
    return { configOptions: this.config.options };
  }

  async unstable_forkSession(
    params: ForkSessionRequest,
  ): Promise<ForkSessionResponse> {
    const { threadId } = await this.setupThreadWithDiagnostics(
      APP_SERVER_METHODS.THREAD_FORK,
      {
        cwd: params.cwd,
        mcpServers: params.mcpServers,
        meta: params._meta as AppServerSessionMeta | undefined,
        threadId: params.sessionId,
        additionalDirectories: params.additionalDirectories ?? undefined,
      },
    );
    return { sessionId: threadId, configOptions: this.config.options };
  }

  async extMethod(
    method: string,
    params: Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    if (!isMethod(method, POSTHOG_METHODS.REFRESH_SESSION)) {
      throw RequestError.methodNotFound(method);
    }
    if (params.mcpServers === undefined) {
      throw new RequestError(
        -32602,
        "refresh_session requires at least one refreshable field (e.g. mcpServers)",
      );
    }
    if (!Array.isArray(params.mcpServers)) {
      throw new RequestError(
        -32602,
        "refresh_session: mcpServers must be an array",
      );
    }
    if (!this.threadId) {
      throw new RequestError(
        -32002,
        "Cannot refresh session before a thread is started",
      );
    }
    if (this.turnInFlight || this.nativeGoalTurnId) {
      throw new RequestError(
        -32002,
        "Cannot refresh session while a prompt turn is in flight",
      );
    }

    await this.refreshThreadMcpServers(params.mcpServers as McpServer[]);
    return { refreshed: true };
  }

  private async refreshThreadMcpServers(servers: McpServer[]): Promise<void> {
    this.mcpRefreshes++;
    this.mcpRefreshing = true;
    try {
      await this.rebindThreadMcpServers(servers);
    } finally {
      this.mcpRefreshing = false;
    }
  }

  private async rebindThreadMcpServers(servers: McpServer[]): Promise<void> {
    const cwd = this.workspaceDirectory;
    let localTools: ReturnType<typeof buildLocalToolsServer> = null;
    try {
      localTools = buildLocalToolsServer(
        { cwd },
        this.localToolsMeta(this.threadSetup?.meta),
      );
    } catch (err) {
      this.logger.warn(
        "local-tools server unavailable on refresh; continuing without it",
        { error: String(err) },
      );
    }
    const mcpServers = toCodexMcpServers(
      [...servers, ...(localTools ? [localTools] : [])],
      { gatePosthogExec: true, toolOnly: this.toolOnly, localTools },
    );
    const config = buildThreadConfig(mcpServers, this.additionalDirectories);
    if (config && localTools && cwd && isTaskRunSandbox(process.env)) {
      config["hooks.state"] = await getMemoryKillHookTrust(this.rpc, cwd);
    }
    const developerInstructions = this.threadSetup?.developerInstructions;

    await this.rpc.request(APP_SERVER_METHODS.THREAD_RESUME, {
      model: this.config.model,
      cwd,
      threadId: this.threadId,
      ...(developerInstructions ? { developerInstructions } : {}),
      ...(config ? { config } : {}),
    });
    this.threadConfig = config;

    this.logger.info("Refreshed codex thread MCP servers", {
      threadId: this.threadId,
      mcpServers: mcpServers ? Object.keys(mcpServers) : [],
      hasLocalTools: !!localTools,
    });
  }

  /** Replay a resumed thread's persisted turns (from the thread/resume response) as session updates. */
  private replayHistory(thread: AppServerThread | undefined): void {
    if (!this.sessionId || !thread?.turns?.length) return;
    for (const turn of thread.turns) {
      for (const item of turn.items ?? []) {
        for (const update of mapHistoryItem(this.sessionId, item)) {
          void this.client.sessionUpdate(update).catch(() => undefined);
        }
      }
    }
  }

  async listSessions(
    params: ListSessionsRequest,
  ): Promise<ListSessionsResponse> {
    try {
      const res = await this.rpc.request<{
        data?: Array<{
          id?: string;
          cwd?: string;
          name?: string | null;
          preview?: string;
        }>;
      }>(APP_SERVER_METHODS.THREAD_LIST, { cwd: params.cwd });
      const sessions = (res?.data ?? [])
        .filter((t) => t?.id)
        .map((t) => ({
          sessionId: t.id as string,
          cwd: t.cwd ?? params.cwd ?? "",
          ...(t.name || t.preview
            ? { title: t.name ?? t.preview ?? undefined }
            : {}),
        }));
      return { sessions };
    } catch (err) {
      this.logger.warn("thread/list failed", { error: String(err) });
      return { sessions: [] };
    }
  }

  private async setupThreadWithDiagnostics(
    method: string,
    params: Parameters<CodexAppServerAgent["setupThread"]>[1],
  ): ReturnType<CodexAppServerAgent["setupThread"]> {
    const initStartedAt = Date.now();
    try {
      return await this.setupThread(method, params);
    } catch (error) {
      this.logger.error("Codex app-server session initialization failed", {
        runtimeAdapter: "codex",
        initializationPhase: method,
        initMs: Date.now() - initStartedAt,
        requestedModel: this.config.model,
        gatewayConfigured: this.gatewayConfigured,
        taskId: params.meta?.taskId,
        taskRunId: params.meta?.taskRunId,
        errorDetail: serializeError(error),
      });
      throw error;
    }
  }

  /** Shared thread setup for start/resume/fork. `threadId` present => resume/fork; absent => new thread. */
  private async setupThread(
    method: string,
    params: {
      cwd?: string;
      mcpServers?: NewSessionRequest["mcpServers"];
      meta?: AppServerSessionMeta;
      threadId?: string;
      additionalDirectories?: string[];
    },
  ): Promise<{ threadId: string; thread: AppServerThread | undefined }> {
    this.threadSetups++;
    this.cancelNextGoalTurn = false;
    this.nativeGoalTurnId = undefined;
    this.subagentParents.clear();
    this.pendingSubagentNotifications.clear();
    this.jsonSchema = params.meta?.jsonSchema ?? undefined;
    this.taskRunId = params.meta?.taskRunId;
    this.environment = params.meta?.environment;
    this.additionalDirectories = params.additionalDirectories;
    this.workspaceDirectory = params.cwd;
    this.config.setInitialMode(params.meta?.permissionMode);
    // Codex doesn't attribute input tokens by source; the baseline seeds the resident floor + system prompt.
    this.usage.setBaseline(buildBaseline(params.meta));
    const contextWikiPath = resolveContextWikiPath(this.contextWiki?.path);
    let developerInstructions = mergeDeveloperInstructions(
      this.developerInstructions,
      flattenSystemPrompt(params.meta?.systemPrompt),
    );
    if (contextWikiPath) {
      developerInstructions = mergeDeveloperInstructions(
        developerInstructions,
        buildContextWikiInstructions(contextWikiPath),
      );
    }
    this.threadSetup = { meta: params.meta, developerInstructions };
    // Degrade gracefully: an unresolvable bundled local-tools script skips it with a
    // warning rather than killing thread setup.
    let localTools: ReturnType<typeof buildLocalToolsServer> = null;
    try {
      localTools = buildLocalToolsServer(
        { cwd: params.cwd },
        this.localToolsMeta(params.meta),
      );
    } catch (err) {
      this.logger.warn(
        "local-tools server unavailable; continuing without it",
        { error: String(err) },
      );
    }
    this.posthogExecPermissionRegex = resolvePostHogExecPermissionRegex(
      params.meta?.posthogExecPermissionRegex,
      (message) =>
        this.logger.warn(
          "Invalid posthogExecPermissionRegex in session metadata; using default",
          { message },
        ),
    );
    const mcpServers = toCodexMcpServers(
      [...(params.mcpServers ?? []), ...(localTools ? [localTools] : [])],
      {
        gatePosthogExec: true,
        requirePosthogMcp: this.environment === "cloud",
        toolOnly: this.toolOnly,
        localTools,
      },
    );
    const config = buildThreadConfig(mcpServers, params.additionalDirectories);
    if (config && localTools && params.cwd && isTaskRunSandbox(process.env)) {
      config["hooks.state"] = await getMemoryKillHookTrust(
        this.rpc,
        params.cwd,
      );
    }

    const sourceThreadId = params.threadId
      ? await resolveCodexSessionThread(this.codexHome, params.threadId)
      : undefined;
    const result = await this.rpc.request<{ thread?: AppServerThread }>(
      method,
      {
        model: this.config.model,
        cwd: params.cwd,
        ...(this.serviceTier ? { serviceTier: this.serviceTier } : {}),
        ...(sourceThreadId ? { threadId: sourceThreadId } : {}),
        ...(developerInstructions ? { developerInstructions } : {}),
        ...(config ? { config } : {}),
      },
    );
    const thread = result?.thread;
    const threadId = thread?.id ?? sourceThreadId;
    if (!threadId) {
      throw new Error(`codex app-server ${method} returned no thread id`);
    }
    this.threadId = threadId;
    this.threadPath = thread?.path ?? undefined;
    this.threadConfig = config;
    this.sessionId =
      method === APP_SERVER_METHODS.THREAD_RESUME && params.threadId
        ? params.threadId
        : threadId;
    this.restoreSubagentRelationships(thread);
    if (method === APP_SERVER_METHODS.THREAD_START && params.meta?.nativeGoal) {
      await this.restoreGoal(params.meta.nativeGoal);
    }
    await this.loadModelConfig();
    this.emitConfigOptions();
    await this.emitAvailableCommands();
    await this.emitSdkSession();
    this.logger.info("Codex app-server thread ready", {
      method,
      threadId,
      mcpServers: mcpServers ? Object.keys(mcpServers) : [],
      hasOutputSchema: !!this.jsonSchema,
      hasLocalTools: !!localTools,
    });
    return { threadId, thread };
  }

  private localToolsMeta(
    meta: AppServerSessionMeta | undefined,
  ): LocalToolsMeta | undefined {
    if (!meta) return this.toolOnly ? { toolOnly: true } : undefined;
    return {
      environment: meta.environment,
      background: meta.mode === "background",
      channelMode: meta.channelMode,
      spokenNarration: resolveSpokenNarration(meta),
      taskId: meta.taskId,
      taskRunId: meta.taskRunId,
      persistence: meta.persistence,
      baseBranch: meta.baseBranch,
      finishTool: meta.finishTool === true,
      finishReportRequired: meta.finishReportRequired === true,
      reportActivityTool: meta.reportActivityTool === true,
      toolOnly: this.toolOnly,
    };
  }

  private async emitSdkSession(): Promise<void> {
    if (!this.taskRunId || !this.sessionId) return;
    await this.client
      .extNotification(
        POSTHOG_NOTIFICATIONS.SDK_SESSION,
        buildSdkSessionParams(
          this.sessionId,
          this.taskRunId,
        ) as unknown as Record<string, unknown>,
      )
      .catch((err) =>
        this.logger.warn("sdk_session extNotification failed", err),
      );
  }

  async setSessionConfigOption(
    params: SetSessionConfigOptionRequest,
  ): Promise<SetSessionConfigOptionResponse> {
    const { configId } = params as { configId?: string };
    const value = (params as { value?: unknown }).value;
    const { modeChanged } = this.config.setOption(configId, value);
    // collaborationMode rides the next turn/start, so a mode switch only needs current_mode_update here.
    if (modeChanged) {
      this.emitCurrentMode(this.config.mode);
      if (this.config.mode !== "plan") this.planHandoffCancel?.();
    }
    this.emitConfigOptions();
    return { configOptions: this.config.options };
  }

  /** Emit current_mode_update on mode change for the host's mode cache. */
  private emitCurrentMode(modeId: string): void {
    if (!this.sessionId) return;
    void this.client
      .sessionUpdate({
        sessionId: this.sessionId,
        update: { sessionUpdate: "current_mode_update", currentModeId: modeId },
      } as unknown as Parameters<AgentSideConnection["sessionUpdate"]>[0])
      .catch(() => undefined);
  }

  private async loadModelConfig(): Promise<void> {
    try {
      const res = await this.rpc.request<{ data?: RawModel[] }>(
        APP_SERVER_METHODS.MODEL_LIST,
        {},
      );
      this.config.loadModels(res?.data ?? []);
    } catch (err) {
      this.logger.warn("model/list failed; using current model only", {
        error: String(err),
      });
      this.config.clearModels();
    }
  }

  private emitConfigOptions(): void {
    if (!this.sessionId) return;
    void this.client
      .sessionUpdate({
        sessionId: this.sessionId,
        update: {
          sessionUpdate: "config_option_update",
          configOptions: this.config.options,
        },
      } as unknown as Parameters<AgentSideConnection["sessionUpdate"]>[0])
      .catch((err) => this.logger.warn("config_option_update failed", err));
  }

  /** skills/list → available_commands_update so the slash-command menu fills. */
  private async emitAvailableCommands(): Promise<void> {
    if (!this.sessionId) return;
    let commands: Array<{
      name: string;
      description: string;
      input?: { hint: string };
    }> = [GOAL_COMMAND, COMPACT_COMMAND];
    try {
      const res = await this.rpc.request<{
        data?: Array<{ skills?: CodexSkill[] }>;
      }>(APP_SERVER_METHODS.SKILLS_LIST, {});
      const skills = (res?.data ?? [])
        .flatMap((entry) => entry?.skills ?? [])
        // Drop explicitly-disabled skills; lenient `!== false` so a malformed payload still shows.
        .filter(
          (skill): skill is CodexSkill & { name: string } =>
            !!skill.name &&
            skill.name !== GOAL_COMMAND.name &&
            skill.name !== COMPACT_COMMAND.name &&
            skill.enabled !== false,
        )
        .map((skill) => ({
          name: skill.name,
          description: skill.description ?? "",
        }));
      commands = [GOAL_COMMAND, COMPACT_COMMAND, ...skills];
    } catch (err) {
      this.logger.warn("skills/list failed", { error: String(err) });
    }
    void this.client
      .sessionUpdate({
        sessionId: this.sessionId,
        update: {
          sessionUpdate: "available_commands_update",
          availableCommands: commands,
        },
      } as unknown as Parameters<AgentSideConnection["sessionUpdate"]>[0])
      .catch(() => undefined);
  }

  async prompt(params: PromptRequest): Promise<PromptResponse> {
    if (!this.threadId) {
      throw new Error("prompt() called before newSession()");
    }
    const isSteer =
      (params._meta as { steer?: unknown } | undefined)?.steer === true;
    if (isSteer && this.session.cancelled) {
      return steerDeclined("cancelled");
    }
    const goalCommand = parseGoalCommand(params.prompt);
    if (goalCommand) {
      this.broadcastUserInput(visiblePromptBlocks(params.prompt));
      await this.handleGoalCommand(goalCommand);
      return isSteer
        ? { stopReason: "end_turn", _meta: { steer: true } }
        : { stopReason: "end_turn" };
    }
    const compactCommand = isCompactCommand(params.prompt);
    if (
      compactCommand &&
      (isSteer || this.turnInFlight || this.nativeGoalTurnId)
    ) {
      this.broadcastAgentText(COMPACT_BUSY_MESSAGE);
      return isSteer
        ? steerDeclined("turn_not_steerable")
        : { stopReason: "end_turn" };
    }
    this.cancelNextGoalTurn = false;
    // Reopen the notification gate (a prior interrupt may have left session.cancelled set).
    if (!isSteer) {
      this.session.cancelled = false;
    }
    if (compactCommand) {
      this.planHandoffCancel?.();
      this.broadcastUserInput(visiblePromptBlocks(params.prompt));
      try {
        return await this.runOwnedTurn(
          APP_SERVER_METHODS.THREAD_COMPACT_START,
          { threadId: this.threadId },
        );
      } catch (error) {
        if (
          classifyGatewayLimitError(
            error instanceof Error ? error.message : String(error),
          ) !== null
        ) {
          throw error;
        }
        this.logger.warn("Codex manual compaction failed", {
          error: String(error),
        });
        return { stopReason: "end_turn", _meta: { compactionFailed: true } };
      }
    }
    // A new prompt while the plan handoff awaits approval implicitly declines it:
    // settle the race so the previous prompt() returns and this one owns the turn.
    this.planHandoffCancel?.();
    // Prepend _meta.prContext (host PR-follow-up / Slack runs) to the FORWARDED prompt,
    // else codex cloud follow-ups lose the PR-review context. The echo omits it.
    const meta = params._meta as
      | {
          prContext?: unknown;
          localSkillContext?: unknown;
          localSkillName?: unknown;
        }
      | undefined;
    const prContext = meta?.prContext;
    // Inline installed local skill definitions (mirrors the Claude adapter):
    // codex's skill catalog is fixed at thread start, so mid-session installs
    // are invisible without this. A bare `/name` command chunk is dropped —
    // the injected context already carries the user's args.
    const localSkillContext =
      typeof meta?.localSkillContext === "string"
        ? meta.localSkillContext
        : null;
    const localSkillName =
      typeof meta?.localSkillName === "string" ? meta.localSkillName : null;
    let forwarded = params.prompt;
    if (localSkillContext) {
      if (localSkillName) {
        let skippedLocalSkillCommand = false;
        forwarded = forwarded.filter((chunk) => {
          if (
            !skippedLocalSkillCommand &&
            isLocalSkillCommandChunk(chunk, localSkillName)
          ) {
            skippedLocalSkillCommand = true;
            return false;
          }
          return true;
        });
      }
      forwarded = [
        { type: "text" as const, text: localSkillContext },
        ...forwarded,
      ];
    }
    const promptBlocks =
      typeof prContext === "string" && prContext.length > 0
        ? [{ type: "text" as const, text: prContext }, ...forwarded]
        : forwarded;
    const input = toCodexInput(promptBlocks);
    if (input.length === 0) {
      // turn/start rejects empty input, so end the turn cleanly.
      this.logger.warn("prompt() had no usable input blocks; ending turn");
      return { stopReason: "end_turn" };
    }
    // Count by type (not input.length): a resource block can fan out to multiple blocks.
    const dropped = params.prompt.filter(
      (b) =>
        b.type !== "text" &&
        b.type !== "image" &&
        b.type !== "resource" &&
        b.type !== "resource_link",
    ).length;
    if (dropped > 0) {
      this.logger.warn("Dropped non-text/non-image prompt blocks", { dropped });
    }
    if (this.turns.isRunning) {
      if (isSteer) {
        return await this.steerRunningTurn(input, params.prompt);
      }
      const steerRes = await this.rpc.request<{ turnId?: string }>(
        APP_SERVER_METHODS.TURN_STEER,
        {
          threadId: this.threadId,
          input,
          expectedTurnId: this.turns.activeTurnId,
        },
      );
      this.turns.onSteered(steerRes?.turnId);
      this.broadcastUserInput(params.prompt);
      return { stopReason: "end_turn", _meta: { steer: true } };
    }
    if (isSteer) {
      return steerDeclined(
        this.turnInFlight ? "turn_not_steerable" : "no_in_flight_turn",
      );
    }
    if (this.turnInFlight) {
      // A turn is pending but has no turnId yet, so we can't steer; fail fast.
      throw new Error("prompt() called while a turn is already in progress");
    }

    // Codex does not echo user input, so emit it only once delivery can proceed.
    this.broadcastUserInput(params.prompt);
    const response = await this.runTurnRecoveringRejectedReasoning(input);
    return this.maybeOfferPlanImplementation(response);
  }

  private get rejectedReasoningClaimed(): boolean {
    return (
      this.rejectedReasoningTurn === "rejected" ||
      this.rejectedReasoningTurn === "cancelled"
    );
  }

  private get turnInFlight(): boolean {
    return this.turns.isPending || this.rejectedReasoningClaimed;
  }

  private async runTurnRecoveringRejectedReasoning(
    input: CodexUserInput[],
  ): Promise<PromptResponse> {
    this.rejectedReasoningTurn = "armed";
    try {
      return await this.runTurn(input);
    } catch (error) {
      if (!this.rejectedReasoningClaimed) throw error;
      return await this.continueOnForkWithoutReasoning(error);
    } finally {
      if (!this.turns.isPending) this.rejectedReasoningTurn = undefined;
    }
  }

  private async continueOnForkWithoutReasoning(
    rejection: unknown,
  ): Promise<PromptResponse> {
    const failedUsage = this.usage.perTurnUsage();
    const abort = new AbortController();
    const cancelled = new Promise<false>((resolve) => {
      abort.signal.addEventListener("abort", () => resolve(false));
    });
    const attempt = { cancel: () => abort.abort(), signal: abort.signal };
    this.reasoningFork = attempt;
    const deadline = setTimeout(() => {
      this.logger.warn("Forking the thread without reasoning items timed out", {
        threadId: this.threadId,
      });
      abort.abort();
    }, REJECTED_REASONING_FORK_DEADLINE_MS);
    const forked =
      !this.session.cancelled &&
      (await Promise.race([this.forkWithoutReasoning(attempt), cancelled]));
    clearTimeout(deadline);
    this.reasoningFork = undefined;
    if (this.session.cancelled || this.rejectedReasoningTurn === "cancelled") {
      await this.emitTurnCompleteSignal("cancelled", failedUsage);
      return {
        stopReason: "cancelled",
        ...(failedUsage ? { usage: failedUsage } : {}),
      };
    }
    if (!forked) {
      await this.emitTurnCompleteSignal("refusal", failedUsage);
      throw rejection;
    }
    this.logger.warn(
      "Provider rejected a replayed reasoning item; continuing on a fork without reasoning items",
      { threadId: this.threadId },
    );
    try {
      const response = await this.runTurn(
        toCodexInput([{ type: "text", text: REJECTED_REASONING_CONTINUATION }]),
        () => this.restoreForkGoal(forked.parentId, forked.goalRevision),
      );
      const usage = mergeUsage(failedUsage, response.usage ?? undefined);
      return { ...response, ...(usage ? { usage } : {}) };
    } catch (error) {
      const data = error instanceof RequestError ? error.data : undefined;
      if (data && typeof data === "object") {
        const fields = data as {
          usage?: NonNullable<PromptResponse["usage"]>;
          madeProgress?: boolean;
        };
        fields.usage = mergeUsage(failedUsage, fields.usage);
        fields.madeProgress = true;
      }
      throw error;
    }
  }

  private async forkWithoutReasoning(attempt: {
    cancel: () => void;
    signal: AbortSignal;
  }): Promise<{ parentId: string; goalRevision: number } | false> {
    const parentId = this.threadId;
    const parentPath = this.threadPath;
    const parentFile = parentPath ? basename(parentPath) : "";
    if (
      !parentId ||
      !parentPath ||
      !parentFile.includes(parentId) ||
      this.mcpRefreshing
    ) {
      return false;
    }
    const sessionId = this.sessionId ?? parentId;
    const refreshes = this.mcpRefreshes;
    const setups = this.threadSetups;
    const owns = () =>
      !this.session.abortController.signal.aborted &&
      this.reasoningFork === attempt &&
      this.threadId === parentId &&
      (this.sessionId ?? parentId) === sessionId &&
      this.mcpRefreshes === refreshes &&
      this.threadSetups === setups;
    const copyId = randomUUID();
    const copyPath = join(
      dirname(parentPath),
      parentFile.replace(parentId, copyId),
    );
    let ownsCopy = true;
    let forkId: string | undefined;
    let adopted = false;
    try {
      await writeRolloutWithoutReasoning(
        parentPath,
        copyPath,
        parentId,
        copyId,
        attempt.signal,
      );
      if (!owns()) return false;
      const developerInstructions = this.threadSetup?.developerInstructions;
      const result = await this.rpc.request<{ thread?: AppServerThread }>(
        APP_SERVER_METHODS.THREAD_FORK,
        {
          threadId: parentId,
          path: copyPath,
          excludeTurns: true,
          model: this.config.model,
          cwd: this.workspaceDirectory,
          ...(this.serviceTier ? { serviceTier: this.serviceTier } : {}),
          ...(developerInstructions ? { developerInstructions } : {}),
          ...(this.threadConfig ? { config: this.threadConfig } : {}),
        },
      );
      forkId = result?.thread?.id;
      if (!forkId || !owns()) return false;
      if (
        !(await recordCodexSessionThread(
          this.codexHome,
          sessionId,
          forkId,
          owns,
        ))
      ) {
        return false;
      }
      this.threadId = forkId;
      this.threadPath = result.thread?.path ?? undefined;
      adopted = true;
      return { parentId, goalRevision: this.goalRevision };
    } catch (error) {
      if ((error as NodeJS.ErrnoException)?.code === "EEXIST") ownsCopy = false;
      this.logger.warn("Forking the thread without reasoning items failed", {
        code: errorCode(error),
      });
      return false;
    } finally {
      if (forkId && !adopted) void this.discardFork(forkId, copyId, copyPath);
      else if (!forkId && ownsCopy) {
        await rm(copyPath, { force: true }).catch(() => undefined);
      }
    }
  }

  private async discardFork(
    forkId: string,
    copyId: string,
    copyPath: string,
  ): Promise<void> {
    try {
      await this.rpc.request(APP_SERVER_METHODS.THREAD_DELETE, {
        threadId: forkId,
      });
    } catch (error) {
      this.logger.warn("Discarding an unused fork failed", {
        code: errorCode(error),
      });
      return;
    }
    await this.rpc
      .request(APP_SERVER_METHODS.THREAD_DELETE, { threadId: copyId })
      .catch(() => undefined);
    await rm(copyPath, { force: true }).catch(() => undefined);
  }

  private async handleGoalCommand(command: GoalCommand): Promise<void> {
    if (!this.threadId) return;
    if (command.kind === "clear") {
      this.cancelNextGoalTurn = true;
      const threadId = this.threadId;
      const result = await this.changeGoal(() =>
        this.rpc.request<{ cleared?: boolean }>(
          APP_SERVER_METHODS.THREAD_GOAL_CLEAR,
          { threadId },
        ),
      );
      await this.emitGoalState(null);
      await this.cancelRunningGoalTurn();
      this.broadcastAgentText(
        result.cleared ? "Goal cleared." : "No goal was set.",
      );
      return;
    }

    if (command.kind === "get") {
      const result = await this.rpc.request<{ goal?: ThreadGoal | null }>(
        APP_SERVER_METHODS.THREAD_GOAL_GET,
        { threadId: this.threadId },
      );
      this.broadcastAgentText(
        result.goal
          ? `Goal ${result.goal.status}: ${result.goal.objective}`
          : "No goal set. Usage: `/goal <objective>`",
      );
      return;
    }

    if (command.kind === "pause") {
      this.cancelNextGoalTurn = true;
    }
    const params =
      command.kind === "set"
        ? { threadId: this.threadId, objective: command.objective }
        : {
            threadId: this.threadId,
            status: command.kind === "pause" ? "paused" : "active",
          };
    const result = await this.changeGoal(() =>
      this.rpc.request<{ goal: ThreadGoal }>(
        APP_SERVER_METHODS.THREAD_GOAL_SET,
        params,
      ),
    );
    await this.emitGoalState(result.goal);
    if (command.kind === "pause") {
      await this.cancelRunningGoalTurn();
    }
    const prefix =
      command.kind === "set"
        ? "Goal set"
        : command.kind === "pause"
          ? "Goal paused"
          : "Goal resumed";
    this.broadcastAgentText(`${prefix}: ${result.goal.objective}`);
  }

  private changeGoal<T>(change: () => Promise<T>): Promise<T> {
    const result = this.goalChanges.then(change).then((value) => {
      this.goalRevision++;
      return value;
    });
    this.goalChanges = result.catch(() => undefined);
    return result;
  }

  private async restoreForkGoal(
    parentId: string,
    goalRevision: number,
  ): Promise<void> {
    const forkId = this.threadId;
    try {
      const { goal } = await this.rpc.request<{ goal?: ThreadGoal | null }>(
        APP_SERVER_METHODS.THREAD_GOAL_GET,
        { threadId: parentId },
      );
      if (!goal) return;
      const current = () =>
        goalRevision === this.goalRevision && this.threadId === forkId;
      const restore = this.goalChanges.then(async () => {
        if (!current()) return;
        if (isExhausted(goal)) {
          await this.emitGoalState(null);
          return;
        }
        const allowance = forkGoalAllowance(goal);
        const result = await this.rpc.request<{ goal: ThreadGoal }>(
          APP_SERVER_METHODS.THREAD_GOAL_SET,
          {
            threadId: forkId,
            objective: goal.objective,
            ...allowance,
            ...(this.session.cancelled && allowance.status === "active"
              ? { status: "paused" }
              : {}),
          },
        );
        await this.emitGoalState(result.goal);
      });
      this.goalChanges = restore.catch(() => undefined);
      await restore;
    } catch (error) {
      this.logger.warn("Restoring the goal on the fork failed", {
        code: errorCode(error),
      });
    }
  }

  private async restoreGoal(goal: NativeGoalState): Promise<void> {
    if (!this.threadId) return;
    const result = await this.rpc.request<{ goal: ThreadGoal }>(
      APP_SERVER_METHODS.THREAD_GOAL_SET,
      {
        threadId: this.threadId,
        objective: goal.objective,
        status: goal.status,
      },
    );
    await this.emitGoalState(result.goal);
  }

  private async emitGoalState(goal: NativeGoalState | null): Promise<void> {
    await this.client
      .extNotification(POSTHOG_NOTIFICATIONS.CODEX_GOAL, { goal })
      .catch((error) =>
        this.logger.warn("Failed to persist Codex goal state", error),
      );
  }

  private async cancelRunningGoalTurn(): Promise<void> {
    if (this.turns.isRunning) {
      this.cancelNextGoalTurn = false;
      await this.interrupt();
      return;
    }
    if (this.nativeGoalTurnId) {
      await this.interruptNativeGoalTurn(this.nativeGoalTurnId);
    }
  }

  private interruptQueuedGoalTurn(turnId: string | undefined): void {
    if (!this.cancelNextGoalTurn || !this.threadId || !turnId) return;
    void this.interruptNativeGoalTurn(turnId);
  }

  private async interruptNativeGoalTurn(turnId: string): Promise<void> {
    if (!this.threadId) return;
    await this.rpc
      .request(APP_SERVER_METHODS.TURN_INTERRUPT, {
        threadId: this.threadId,
        turnId,
      })
      .then(() => {
        this.cancelNextGoalTurn = false;
        if (this.nativeGoalTurnId === turnId) {
          this.nativeGoalTurnId = undefined;
        }
      })
      .catch((error) =>
        this.logger.warn("Native goal turn interrupt failed", error),
      );
  }

  private turnStartParams(input: CodexUserInput[]): Record<string, unknown> {
    if (this.toolOnly) {
      return {
        ...this.modeTurnStartParams(input),
        approvalPolicy: TOOL_ONLY_APPROVAL_POLICY,
        sandboxPolicy: TOOL_ONLY_SANDBOX_POLICY,
      };
    }
    return this.modeTurnStartParams(input);
  }

  private modeTurnStartParams(
    input: CodexUserInput[],
  ): Record<string, unknown> {
    const approvalPolicy = this.config.approvalPolicy();
    const sandboxPolicy = this.sandboxPolicyForTurn();
    const outputSchema = this.jsonSchema
      ? toStrictOutputSchema(this.jsonSchema)
      : null;
    return {
      threadId: this.threadId,
      input,
      model: this.config.model,
      ...(this.config.effort ? { effort: this.config.effort } : {}),
      // Always request a reasoning summary; the default "auto" can skip it on trivial turns.
      summary: "detailed",
      // Picker preset applied per-turn. codex keeps turn overrides for subsequent turns,
      // so every mode sends its full policy — omitting a field would leave the previous
      // mode's value active (e.g. plan's readOnly sandbox bleeding into auto).
      ...(approvalPolicy ? { approvalPolicy } : {}),
      // Pushed every turn — codex remembers the last mode, so switching back from plan must be explicit.
      collaborationMode: this.config.collaborationModeForTurn(),
      // Skipped on cloud, where a non-danger sandbox re-engages the unavailable
      // linux-sandbox and panics; the enclosing docker/Modal sandbox isolates instead.
      ...(this.environment !== "cloud" && sandboxPolicy
        ? { sandboxPolicy }
        : {}),
      // Constrain the final message to the task schema for parseable structured output.
      ...(outputSchema ? { outputSchema } : {}),
    };
  }

  private async interruptTurn(turnId: string, label: string): Promise<void> {
    await this.rpc
      .request(APP_SERVER_METHODS.TURN_INTERRUPT, {
        threadId: this.threadId,
        turnId,
      })
      .catch((err) => this.logger.warn(label, err));
  }

  private async steerRunningTurn(
    input: CodexUserInput[],
    prompt: PromptRequest["prompt"],
  ): Promise<PromptResponse> {
    if (this.steering) {
      return steerDeclined("steer_in_flight");
    }
    this.steering = true;
    try {
      const turnId = this.session.cancelled
        ? undefined
        : this.turns.markInterrupted();
      if (!turnId) {
        return steerDeclined("cancelled");
      }
      await this.interruptTurn(turnId, "steer turn/interrupt failed");
      this.planProposal = undefined;
      this.streamedPlanToolCallId = undefined;
      let started: { turn?: { id?: string } };
      try {
        started = await this.rpc.request<{ turn?: { id?: string } }>(
          APP_SERVER_METHODS.TURN_START,
          this.turnStartParams(input),
        );
      } catch (err) {
        this.logger.warn("steer continuation turn/start failed", err);
        if (!this.turns.clearInterrupted(turnId)) {
          await this.finalizeTurn("cancelled");
        }
        return steerDeclined("continuation_failed");
      }
      this.usage.carryForNativeTurn();
      if (this.session.cancelled) {
        const orphanId = this.turns.markInterrupted(started?.turn?.id);
        this.logger.warn(
          "cancel raced the steer continuation; interrupting it",
          {
            turnId: orphanId,
          },
        );
        if (orphanId) {
          await this.interruptTurn(
            orphanId,
            "orphan continuation interrupt failed",
          );
        }
        return steerDeclined("cancelled");
      }
      this.turns.onSteered(started?.turn?.id);
      this.broadcastUserInput(prompt);
      return { stopReason: "end_turn", _meta: { steer: true } };
    } finally {
      this.steering = false;
    }
  }

  /** Start one codex turn and await its completion. */
  private runTurn(
    input: CodexUserInput[],
    afterStart?: () => Promise<void>,
  ): Promise<PromptResponse> {
    return this.runOwnedTurn(
      APP_SERVER_METHODS.TURN_START,
      this.turnStartParams(input),
      afterStart,
    );
  }

  private async runOwnedTurn(
    method: string,
    params: Record<string, unknown>,
    afterStart?: () => Promise<void>,
  ): Promise<PromptResponse> {
    this.lastAgentMessage = "";
    this.lastTurnError = undefined;
    this.resetUsage();
    this.turnMadeProgress = false;
    this.planProposal = undefined;
    this.streamedPlanToolCallId = undefined;
    // A new turn owns the idle boundary; its own completion emits the signal.
    this.deferredTurnComplete = undefined;
    const { completion, turn } = this.turns.begin();
    try {
      const started = await this.rpc.request<{ turn?: { id?: string } }>(
        method,
        params,
      );
      const startedId = started?.turn?.id;
      if (
        startedId &&
        (turn !== this.turns.currentGeneration || !this.turns.isPending)
      ) {
        this.turns.markInterrupted(startedId);
        await this.interruptTurn(startedId, "late turn/interrupt failed");
      } else {
        if (!this.turns.activeTurnId && !this.nativeGoalTurnId) {
          this.turns.onStarted(startedId);
        }
        void afterStart?.();
      }
      return await completion;
    } finally {
      this.turns.finishPrompt(turn);
    }
  }

  /**
   * codex plan mode finalizes with a <proposed_plan> item and (by design) never
   * asks "should I proceed?" — the client owns the handoff. Mirror the Claude
   * ExitPlanMode flow: offer to implement; on accept switch the mode and run
   * the implementation turn inside the same prompt() call. Plan feedback loops
   * back into another plan turn, whose revised plan prompts again.
   */
  private async maybeOfferPlanImplementation(
    response: PromptResponse,
  ): Promise<PromptResponse> {
    let result = response;
    try {
      while (
        result.stopReason === "end_turn" &&
        this.config.mode === "plan" &&
        this.planProposal &&
        !this.session.cancelled
      ) {
        const proposal = this.planProposal;
        this.planProposal = undefined;
        const outcome = await this.requestPlanImplementation(proposal);
        // Re-check after the await: a cancel that raced the response wins, so a
        // late accept can never start implementation on a cancelled prompt.
        if (this.session.cancelled) {
          if (outcome.kind === "implement") {
            this.completePlanApprovalToolCall(outcome.toolCallId, "failed");
          }
          result = { ...result, stopReason: "cancelled" };
          break;
        }
        // A picker change while approval was open owns the mode. Never let a
        // stale approval overwrite it with a broader implementation mode.
        if (this.config.mode !== "plan") {
          if (outcome.kind === "implement") {
            this.completePlanApprovalToolCall(outcome.toolCallId, "failed");
          }
          break;
        }
        if (outcome.kind === "implement") {
          this.completePlanApprovalToolCall(outcome.toolCallId, "completed");
          this.config.setOption("mode", outcome.mode);
          this.emitCurrentMode(outcome.mode);
          this.emitConfigOptions();
          result = mergePromptResponses(
            result,
            await this.runFollowUpTurn(IMPLEMENT_PLAN_MESSAGE),
          );
          break;
        }
        if (outcome.kind === "feedback") {
          result = mergePromptResponses(
            result,
            await this.runFollowUpTurn(outcome.feedback),
          );
          continue;
        }
        break;
      }
    } finally {
      await this.flushDeferredTurnComplete(result.stopReason);
    }
    return result;
  }

  /**
   * Emit the idle signal the handoff's plan turn deferred, unless a newer turn
   * took over the boundary (a follow-up turn clears the deferral in runTurn and
   * emits its own completion; a preempting prompt() does the same).
   */
  private async flushDeferredTurnComplete(reason: StopReason): Promise<void> {
    const deferred = this.deferredTurnComplete;
    this.deferredTurnComplete = undefined;
    if (!deferred || this.turns.isPending) return;
    await this.emitTurnCompleteSignal(reason, deferred.usage);
  }

  /** Run an adapter-initiated turn, echoed as a user message like a host prompt. */
  private async runFollowUpTurn(text: string): Promise<PromptResponse> {
    this.broadcastUserInput([{ type: "text", text }]);
    return this.runTurnRecoveringRejectedReasoning(
      toCodexInput([{ type: "text", text }]),
    );
  }

  /**
   * The ExitPlanMode-style approval: a switch_mode tool call (routes the host
   * to its plan-approval UI) whose option ids are codex mode ids. Cancel or a
   * failed prompt stays in plan mode — never silently start implementing.
   */
  private async requestPlanImplementation(proposal: {
    itemId: string;
    text: string;
  }): Promise<
    | {
        kind: "implement";
        mode: "auto" | "full-access";
        toolCallId: string;
      }
    | { kind: "feedback"; feedback: string }
    | { kind: "stay" }
  > {
    const toolCallId = `${proposal.itemId}:implement`;
    const toolCall = this.buildPlanApprovalToolCall(proposal);
    this.emitPlanProposal(toolCall, proposal.text);
    const options = [
      {
        optionId: "auto",
        name: 'Yes, and use "auto" mode',
        kind: "allow_always" as const,
      },
      ...(ALLOW_BYPASS
        ? [
            {
              optionId: "full-access",
              name: "Yes, and auto-approve everything",
              kind: "allow_always" as const,
            },
          ]
        : []),
      {
        optionId: "reject_with_feedback",
        name: "No, and tell Codex what to do differently",
        kind: "reject_once" as const,
        _meta: { customInput: true },
      },
    ];
    // Accept only what was offered: a stale or malformed response must not
    // select a mode that was hidden from the approval UI.
    const offered = new Set(options.map((o) => o.optionId));
    const permission = this.client
      .requestPermission({
        sessionId: this.sessionId,
        toolCall,
        options,
      } as unknown as Parameters<AgentSideConnection["requestPermission"]>[0])
      .then(
        (res: RequestPermissionResponse) => ({ failed: false as const, res }),
        (err: unknown) => ({ failed: true as const, err }),
      );
    // Race against cancellation so cancel/close (or a preempting prompt) settles
    // the handoff instead of leaving prompt() pending on UI that may never answer.
    const cancelled = new Promise<undefined>((resolve) => {
      this.planHandoffCancel = () => resolve(undefined);
    });
    const settled = await Promise.race([permission, cancelled]);
    this.planHandoffCancel = undefined;
    if (!settled) {
      this.completePlanApprovalToolCall(toolCallId, "failed");
      return { kind: "stay" };
    }
    if (settled.failed) {
      this.completePlanApprovalToolCall(toolCallId, "failed");
      this.logger.warn("plan implementation prompt failed; staying in plan", {
        error: String(settled.err),
      });
      // Without this the user sees nothing and Plan mode just sits there.
      this.broadcastAgentText(
        'The plan approval prompt could not be shown. Still in Plan mode — switch the mode to Auto and send "Implement the plan." to proceed.',
      );
      return { kind: "stay" };
    }
    const response = settled.res;
    if (this.session.cancelled || response.outcome.outcome !== "selected") {
      this.completePlanApprovalToolCall(toolCallId, "failed");
      return { kind: "stay" };
    }
    const optionId = response.outcome.optionId;
    if (!offered.has(optionId)) {
      this.completePlanApprovalToolCall(toolCallId, "failed");
      return { kind: "stay" };
    }
    if (optionId === "auto") {
      return { kind: "implement", mode: "auto", toolCallId };
    }
    // Double-gated: only ever offered under ALLOW_BYPASS, and re-checked here.
    if (optionId === "full-access" && ALLOW_BYPASS) {
      return { kind: "implement", mode: "full-access", toolCallId };
    }
    if (optionId === "reject_with_feedback") {
      const feedback = (response as { _meta?: { customInput?: unknown } })._meta
        ?.customInput;
      if (typeof feedback === "string" && feedback.trim()) {
        this.completePlanApprovalToolCall(toolCallId, "failed");
        return { kind: "feedback", feedback: feedback.trim() };
      }
    }
    this.completePlanApprovalToolCall(toolCallId, "failed");
    return { kind: "stay" };
  }

  private buildPlanApprovalToolCall(proposal: {
    itemId: string;
    text: string;
  }): {
    toolCallId: string;
    title: string;
    kind: "switch_mode";
    content: Array<{
      type: "content";
      content: { type: "text"; text: string };
    }>;
    rawInput: { plan: string };
  } {
    return {
      toolCallId: `${proposal.itemId}:implement`,
      title: "Ready to code?",
      kind: "switch_mode",
      content: [
        {
          type: "content",
          content: { type: "text", text: proposal.text },
        },
      ],
      rawInput: { plan: proposal.text },
    };
  }

  private emitPlanProposal(
    toolCall: ReturnType<CodexAppServerAgent["buildPlanApprovalToolCall"]>,
    text: string,
  ): void {
    if (this.streamedPlanToolCallId === toolCall.toolCallId) {
      this.emitPlanApprovalToolCall({
        sessionUpdate: "tool_call_update",
        toolCallId: toolCall.toolCallId,
        status: "in_progress",
        content: [{ type: "content", content: { type: "text", text } }],
        rawInput: { plan: text },
      });
      return;
    }
    this.streamedPlanToolCallId = toolCall.toolCallId;
    this.emitPlanApprovalToolCall({
      sessionUpdate: "tool_call",
      ...toolCall,
      status: "in_progress",
    });
  }

  private completePlanApprovalToolCall(
    toolCallId: string,
    status: "completed" | "failed",
  ): void {
    this.emitPlanApprovalToolCall({
      sessionUpdate: "tool_call_update",
      toolCallId,
      status,
    });
  }

  private emitPlanApprovalToolCall(update: Record<string, unknown>): void {
    const notification = {
      sessionId: this.sessionId,
      update,
    } as unknown as Parameters<AgentSideConnection["sessionUpdate"]>[0];
    this.appendPlanApprovalNotification(notification);
    void this.client.sessionUpdate(notification).catch((error) => {
      this.logger.warn("Failed to emit plan approval tool call update", {
        error: String(error),
        sessionUpdate: update.sessionUpdate,
        toolCallId: update.toolCallId,
      });
    });
  }

  private appendPlanApprovalNotification(
    notification: Parameters<AgentSideConnection["sessionUpdate"]>[0],
  ): void {
    const update = notification.update as Record<string, unknown>;
    if (
      update.sessionUpdate === "tool_call_update" &&
      update.status === "in_progress" &&
      typeof update.toolCallId === "string"
    ) {
      for (
        let index = this.session.notificationHistory.length - 1;
        index >= 0;
        index--
      ) {
        const previous = this.session.notificationHistory[index] as unknown as {
          update?: Record<string, unknown>;
        };
        if (
          previous.update?.sessionUpdate === "tool_call_update" &&
          previous.update.status === "in_progress" &&
          previous.update.toolCallId === update.toolCallId
        ) {
          this.session.notificationHistory[index] = notification;
          return;
        }
      }
    }
    this.appendNotification(this.sessionId, notification);
  }

  /** Emit a plain agent message (user-facing status the model didn't produce). */
  private broadcastAgentText(text: string): void {
    if (!this.sessionId) return;
    const notification = {
      sessionId: this.sessionId,
      update: {
        sessionUpdate: "agent_message_chunk",
        content: { type: "text", text },
      },
    } as unknown as Parameters<AgentSideConnection["sessionUpdate"]>[0];
    this.emitSessionNotification(notification);
  }

  /** The mode's sandbox with the session's extra writable roots folded into workspaceWrite. */
  private sandboxPolicyForTurn(): CodexSandboxPolicy | undefined {
    const policy = this.config.sandboxPolicy();
    if (
      policy?.type === "workspaceWrite" &&
      this.additionalDirectories?.length
    ) {
      const writableRoots = [
        this.workspaceDirectory,
        ...this.additionalDirectories,
      ].filter((root): root is string => !!root);
      if (writableRoots.length) {
        return { ...policy, writableRoots: [...new Set(writableRoots)] };
      }
    }
    return policy;
  }

  /** Echo each user prompt block (text + image, so an image-only turn still renders) for the host log/UI. */
  private broadcastUserInput(prompt: PromptRequest["prompt"]): void {
    if (!this.sessionId) return;
    for (const block of visiblePromptBlocks(prompt)) {
      if (block.type !== "text" && block.type !== "image") continue;
      void this.client
        .sessionUpdate({
          sessionId: this.sessionId,
          update: {
            sessionUpdate: "user_message_chunk",
            content: block,
          },
        })
        .catch(() => undefined);
    }
  }

  private resetUsage(): void {
    this.usage.resetForTurn();
  }

  protected async interrupt(): Promise<void> {
    // Settle a pending plan-approval race first so prompt() returns instead of
    // waiting on approval UI that may never answer after a cancel.
    this.planHandoffCancel?.();
    if (this.rejectedReasoningTurn === "rejected") {
      this.rejectedReasoningTurn = "cancelled";
      this.reasoningFork?.cancel();
    }
    // Stop the server, then finalize through the shared path so a cancelled turn still emits
    // the cloud idle signal (finalizeTurn claims idempotently). turn/interrupt requires BOTH
    // threadId and turnId (else -32600); skip the RPC when no turn started.
    const turnId = this.turns.markInterrupted();
    if (this.threadId && turnId) {
      await this.interruptTurn(turnId, "turn/interrupt failed");
    }
    await this.finalizeTurn("cancelled");
  }

  async closeSession(): Promise<void> {
    this.commandOutputs.clear();
    this.subagentParents.clear();
    this.pendingSubagentNotifications.clear();
    this.nativeGoalTurnId = undefined;
    this.session.abortController.abort();
    this.session.cancelled = true;
    this.planHandoffCancel?.();
    this.turns.close("cancelled");
    this.session.settingsManager.dispose();
    // Close the transport BEFORE kill() destroys the stdio streams (else close() blocks on
    // an ack that never arrives). Bounded so cleanup can't hang the caller.
    await Promise.race([
      this.rpc.close().catch(() => undefined),
      new Promise<void>((resolve) => setTimeout(resolve, 2000)),
    ]);
    this.proc?.kill();
  }

  private handleNotification(method: string, params: unknown): void {
    const notificationThreadId = readNotificationThreadId(params);
    const isMainThread =
      !notificationThreadId || notificationThreadId === this.threadId;
    const relatedSubagentThreadIds = this.captureSubagentRelationship(
      method,
      params,
      notificationThreadId,
    );
    const mappedParams = isMainThread
      ? this.withBufferedCommandOutput(method, params)
      : params;

    if (this.sessionId && !this.session.cancelled) {
      const notification = mapAppServerNotification(
        this.sessionId,
        method,
        mappedParams,
      );
      const visibleNotification = isMainThread
        ? notification
        : this.mapSubagentNotification(notification, notificationThreadId);
      if (visibleNotification) {
        this.emitSessionNotification(visibleNotification);
      } else if (
        notification &&
        notificationThreadId &&
        isSubagentActivityNotification(notification)
      ) {
        const pending =
          this.pendingSubagentNotifications.get(notificationThreadId) ?? [];
        pending.push(notification);
        this.pendingSubagentNotifications.set(notificationThreadId, pending);
      }
      for (const threadId of relatedSubagentThreadIds) {
        this.flushSubagentNotifications(threadId);
      }
    }

    if (method === APP_SERVER_NOTIFICATIONS.ITEM_STARTED) {
      this.mcp.capture(params);
    }
    if (method === APP_SERVER_NOTIFICATIONS.ITEM_COMPLETED) {
      this.mcp.release(params);
    }

    if (!isMainThread) return;

    if (method === APP_SERVER_NOTIFICATIONS.TURN_STARTED) {
      // Capture the active turn id (steer precondition / interrupt target).
      const turnId = (params as { turn?: { id?: string } })?.turn?.id;
      if (turnId && this.turns.isInterrupted(turnId)) {
        // codex refuses turn/interrupt until the turn has started.
        void this.interruptTurn(turnId, "turn/interrupt on start failed");
      } else {
        if (!this.turns.isPending && turnId) {
          this.nativeGoalTurnId = turnId;
          void this.client
            .extNotification(POSTHOG_NOTIFICATIONS.BACKGROUND_TURN_STARTED, {
              sessionId: this.sessionId,
            })
            .catch((error) =>
              this.logger.warn("Background turn start notification failed", {
                code: errorCode(error),
              }),
            );
        }
        this.turns.onStarted(turnId);
        this.interruptQueuedGoalTurn(turnId);
      }
    }

    // codex auto-compaction surfaces as a contextCompaction item: item/started → in progress,
    // item/completed → boundary (codex emits no separate thread/compacted; that's a guarded
    // fallback). compactionActive dedupes to one boundary per compaction.
    const isCompactionItem =
      (params as { item?: { type?: string } })?.item?.type ===
      "contextCompaction";
    if (
      method === APP_SERVER_NOTIFICATIONS.ITEM_STARTED &&
      isCompactionItem &&
      !this.compactionActive
    ) {
      this.compactionActive = true;
      this.emitCompactionStarted();
    }
    if (
      this.compactionActive &&
      ((method === APP_SERVER_NOTIFICATIONS.ITEM_COMPLETED &&
        isCompactionItem) ||
        method === APP_SERVER_NOTIFICATIONS.CONTEXT_COMPACTED)
    ) {
      this.compactionActive = false;
      this.emitCompactionBoundary();
    }

    if (method === APP_SERVER_NOTIFICATIONS.ITEM_COMPLETED) {
      const itemType = (params as { item?: AppServerItem })?.item?.type;
      if (
        itemType &&
        [
          "commandExecution",
          "fileChange",
          "mcpToolCall",
          "dynamicToolCall",
          "collabAgentToolCall",
        ].includes(itemType)
      ) {
        this.turnMadeProgress = true;
      }
      this.captureAgentMessage(params);
      this.capturePlanProposal(params);
    }
    if (method === APP_SERVER_NOTIFICATIONS.PLAN_DELTA) {
      this.captureStreamedPlanProposal(params);
    }

    if (method === APP_SERVER_NOTIFICATIONS.TOKEN_USAGE_UPDATED) {
      this.emitUsageExtNotification(params);
    }

    if (method === APP_SERVER_NOTIFICATIONS.TURN_COMPLETED) {
      this.commandOutputs.clear();
      const turn = (
        params as {
          turn?: {
            id?: string;
            status?: string;
            error?: { message?: unknown };
          };
        }
      )?.turn;
      const completedNativeGoalTurn = turn?.id === this.nativeGoalTurnId;
      if (completedNativeGoalTurn) {
        this.nativeGoalTurnId = undefined;
        this.endCompaction(mapTurnStopReason(turn?.status));
        void this.client
          .extNotification(POSTHOG_NOTIFICATIONS.BACKGROUND_TURN_COMPLETE, {
            sessionId: this.sessionId,
            stopReason: mapTurnStopReason(turn?.status),
          })
          .catch((error) =>
            this.logger.warn(
              "Background turn completion notification failed",
              error,
            ),
          );
      }
      // Drop the late completion of an already-interrupted turn (else it cancels the follow-up).
      if (this.turns.shouldDropCompletion(turn?.id)) return;
      if (turn?.status === "failed") {
        // codex reports the terminal cause on the completion itself. Prefer it
        // over the last retry message, which can be stale or never arrived.
        const refreshFailure = this.chatgptAuthRefreshFailure;
        this.chatgptAuthRefreshFailure = undefined;
        const terminalCause =
          refreshFailure ??
          (typeof turn.error?.message === "string" ? turn.error.message : "");
        this.deferFailedTurnFinalization(
          turn?.id,
          this.turns.currentGeneration,
          terminalCause,
        );
        return;
      }
      void this.finalizeTurn(mapTurnStopReason(turn?.status));
    }

    if (method === APP_SERVER_NOTIFICATIONS.MCP_STARTUP_STATUS) {
      const startup = params as {
        name?: string;
        status?: string;
        error?: string | null;
      };
      if (startup?.status === "failed") {
        this.logger.warn("MCP server failed to start; its tools are absent", {
          server: startup.name,
          error: startup.error,
        });
      }
    }

    if (method === APP_SERVER_NOTIFICATIONS.ERROR) {
      // Every error carries a cause worth keeping. A non-retried one also resolves
      // the turn, so prompt() returns rather than hangs.
      const { willRetry, turnId, error } = (params ?? {}) as {
        willRetry?: boolean;
        turnId?: string;
        error?: { message?: unknown; codexErrorInfo?: unknown };
      };
      if (turnId && turnId !== this.turns.activeTurnId) {
        return;
      }
      const refreshFailure = this.chatgptAuthRefreshFailure;
      if (willRetry === false) this.chatgptAuthRefreshFailure = undefined;
      const message =
        refreshFailure ??
        (typeof error?.message === "string" ? error.message : "");
      // Keep the newest cause even while codex retries: when the retries run out the
      // turn dies through `turn/completed`, which carries no error text of its own.
      // Bind it to the turn so a later steered turn cannot inherit this cause.
      if (message) {
        this.lastTurnError = {
          turnId: turnId ?? this.turns.activeTurnId,
          message,
        };
      }
      if (willRetry === false) {
        this.logger.warn("codex app-server fatal error notification", {
          params,
        });
        const codexErrorInfo =
          typeof error?.codexErrorInfo === "string"
            ? error.codexErrorInfo
            : undefined;
        // A gateway billing denial rejects the prompt so the host classifies
        // it and shows the upgrade gate. It must be a RequestError: a plain
        // Error serializes to a bare "Internal error" at the ACP boundary,
        // which the host reads as fatal and answers with a respawn loop.
        if (classifyGatewayLimitError(message) !== null) {
          void this.failTurn(RequestError.internalError(undefined, message));
          return;
        }
        if (
          codexErrorInfo !== "cyberPolicy" &&
          !message.toLowerCase().includes("usage policy") &&
          this.claimRejectedReasoningTurn(message)
        ) {
          void this.failTurn(this.classifiedTurnFailure(message).error, false);
          return;
        }
        if (
          !isRejectedReasoningItemError(message) &&
          (message.includes("413") ||
            message.toLowerCase().includes("request body too large"))
        ) {
          void this.failTurn(
            RequestError.internalError(
              undefined,
              "This conversation is too large to continue. Start a new task and carry over a text summary instead of image or tool output.",
            ),
          );
          return;
        }
        let policyErrorMessage: string | null = null;
        if (codexErrorInfo === "cyberPolicy") {
          policyErrorMessage = CYBER_POLICY_ERROR_MESSAGE;
        } else if (message.toLowerCase().includes("usage policy")) {
          policyErrorMessage = POLICY_ERROR_MESSAGE;
        }
        if (policyErrorMessage) {
          void this.refuseTurnWithMessage(policyErrorMessage);
          return;
        }
        // ChatGPT's own usage limit, not a PostHog gateway denial — show the
        // account's real reason (it already includes a reset time) instead
        // of the generic fallback below.
        if (codexErrorInfo === "usageLimitExceeded" && message) {
          void this.refuseTurnWithMessage(message);
          return;
        }
        // The client displays the full cause. The error data keeps only the
        // fields that can enter wider diagnostic sinks.
        const failure = this.classifiedTurnFailure(message);
        void this.failTurn(
          failure.error,
          !isRetryableUpstreamErrorClassification(failure.classification),
        );
      }
    }
  }

  private captureSubagentRelationship(
    method: string,
    params: unknown,
    senderThreadId: string | undefined,
  ): string[] {
    if (
      method !== APP_SERVER_NOTIFICATIONS.ITEM_STARTED &&
      method !== APP_SERVER_NOTIFICATIONS.ITEM_COMPLETED
    ) {
      return [];
    }
    const item = (params as { item?: AppServerItem })?.item;
    return this.captureSubagentRelationshipItem(item, senderThreadId);
  }

  private restoreSubagentRelationships(
    thread: AppServerThread | undefined,
  ): void {
    for (const turn of thread?.turns ?? []) {
      for (const item of turn.items ?? []) {
        this.captureSubagentRelationshipItem(item, item.senderThreadId);
      }
    }
  }

  private captureSubagentRelationshipItem(
    item: AppServerItem | undefined,
    senderThreadId: string | undefined,
  ): string[] {
    if (
      item?.type !== "collabAgentToolCall" ||
      (item.tool !== "spawnAgent" &&
        item.tool !== "resumeAgent" &&
        item.tool !== "sendInput") ||
      !item.id ||
      !item.receiverThreadIds?.length
    ) {
      return [];
    }
    const parentToolCallId =
      senderThreadId && senderThreadId !== this.threadId
        ? subagentToolCallId(senderThreadId, item.id)
        : item.id;
    for (const receiverThreadId of item.receiverThreadIds) {
      this.subagentParents.set(receiverThreadId, parentToolCallId);
    }
    return item.receiverThreadIds;
  }

  private emitSessionNotification(notification: SessionNotification): void {
    if (!this.sessionId) return;
    void this.client
      .sessionUpdate(notification)
      .catch((err) => this.logger.warn("sessionUpdate failed", err));
    this.appendNotification(this.sessionId, notification);
  }

  private flushSubagentNotifications(threadId: string): void {
    const pending = this.pendingSubagentNotifications.get(threadId);
    if (!pending) return;
    this.pendingSubagentNotifications.delete(threadId);
    for (const notification of pending) {
      const visibleNotification = this.mapSubagentNotification(
        notification,
        threadId,
      );
      if (visibleNotification) {
        this.emitSessionNotification(visibleNotification);
      }
    }
  }

  private mapSubagentNotification(
    notification: SessionNotification | null,
    threadId: string | undefined,
  ): SessionNotification | null {
    if (!notification || !threadId) return null;
    const parentToolCallId = this.subagentParents.get(threadId);
    if (!parentToolCallId) return null;
    if (!isSubagentActivityNotification(notification)) return null;
    const update = notification.update;
    const toolCallId = update.toolCallId
      ? subagentToolCallId(threadId, update.toolCallId)
      : undefined;
    if (update.sessionUpdate === "tool_call_update") {
      return {
        ...notification,
        update: { ...update, ...(toolCallId ? { toolCallId } : {}) },
      } as SessionNotification;
    }
    const existingPosthog = (update._meta?.posthog ?? {}) as Record<
      string,
      unknown
    >;
    return {
      ...notification,
      update: {
        ...update,
        ...(toolCallId ? { toolCallId } : {}),
        _meta: {
          ...update._meta,
          posthog: {
            toolName:
              typeof existingPosthog.toolName === "string"
                ? existingPosthog.toolName
                : "subagent_activity",
            ...existingPosthog,
            parentToolCallId,
          },
        },
      },
    } as SessionNotification;
  }

  private withBufferedCommandOutput(method: string, params: unknown): unknown {
    if (!params || typeof params !== "object") {
      return params;
    }
    const value = params as {
      itemId?: unknown;
      delta?: unknown;
      item?: Record<string, unknown>;
    };

    if (method === APP_SERVER_NOTIFICATIONS.COMMAND_OUTPUT_DELTA) {
      if (typeof value.itemId === "string" && typeof value.delta === "string") {
        this.commandOutputs.set(
          value.itemId,
          `${this.commandOutputs.get(value.itemId) ?? ""}${value.delta}`,
        );
      }
      return params;
    }

    if (method !== APP_SERVER_NOTIFICATIONS.ITEM_COMPLETED) {
      return params;
    }

    const itemId = value.item?.id;
    if (typeof itemId !== "string") {
      return params;
    }

    const output = this.commandOutputs.get(itemId);
    this.commandOutputs.delete(itemId);
    if (
      value.item?.type !== "commandExecution" ||
      value.item.aggregatedOutput != null ||
      !output
    ) {
      return params;
    }

    return {
      ...value,
      item: { ...value.item, aggregatedOutput: output },
    };
  }

  /** Track the latest assistant message so the final one feeds structured output. */
  private captureAgentMessage(params: unknown): void {
    const item = (params as { item?: { type?: string; text?: string } })?.item;
    if (item?.type === "agentMessage" && typeof item.text === "string") {
      this.lastAgentMessage = item.text;
    }
  }

  /** Remember the turn's completed plan item (codex plan mode's authoritative <proposed_plan>). */
  private capturePlanProposal(params: unknown): void {
    const item = (
      params as { item?: { type?: string; id?: string; text?: string } }
    )?.item;
    if (item?.type === "plan" && typeof item.text === "string" && item.text) {
      this.planProposal = {
        itemId: item.id ?? "codex-plan",
        text: item.text.slice(0, MAX_PLAN_PROPOSAL_CHARS),
      };
      if (this.config.mode === "plan" && this.streamedPlanToolCallId) {
        this.emitPlanProposal(
          this.buildPlanApprovalToolCall(this.planProposal),
          this.planProposal.text,
        );
      }
    }
  }

  /** Accumulate the proposal stream used by codex builds that emit no completed plan item. */
  private captureStreamedPlanProposal(params: unknown): void {
    const { itemId, delta } = params as {
      itemId?: unknown;
      delta?: unknown;
    };
    if (typeof delta !== "string" || !delta) return;
    const proposalId =
      typeof itemId === "string" && itemId
        ? itemId
        : (this.planProposal?.itemId ?? "codex-plan");
    const previousText =
      this.planProposal?.itemId === proposalId ? this.planProposal.text : "";
    const remainingChars = MAX_PLAN_PROPOSAL_CHARS - previousText.length;
    if (remainingChars <= 0) return;
    this.planProposal = {
      itemId: proposalId,
      text: previousText + delta.slice(0, remainingChars),
    };
    if (this.config.mode === "plan") {
      this.emitPlanProposal(
        this.buildPlanApprovalToolCall(this.planProposal),
        this.planProposal.text,
      );
    }
  }

  /** Compaction started: emit `_posthog/status` so the host sets `isCompacting` (gates steer/queue). */
  private emitCompactionStarted(): void {
    if (!this.sessionId) return;
    void this.client
      .extNotification(POSTHOG_NOTIFICATIONS.STATUS, {
        sessionId: this.sessionId,
        status: "compacting",
      })
      .catch(() => undefined);
  }

  /** Compaction finished: emit `_posthog/compact_boundary` (host clears isCompacting) + a transcript marker. */
  private emitCompactionBoundary(): void {
    if (!this.sessionId) return;
    void this.client
      .extNotification(POSTHOG_NOTIFICATIONS.COMPACT_BOUNDARY, {
        sessionId: this.sessionId,
      })
      .catch(() => undefined);
    void this.client
      .sessionUpdate({
        sessionId: this.sessionId,
        update: {
          sessionUpdate: "agent_message_chunk",
          content: { type: "text", text: "\n\nContext compacted." },
        },
      })
      .catch(() => undefined);
  }

  private endCompaction(reason: StopReason, error?: string): void {
    if (!this.compactionActive) return;
    this.compactionActive = false;
    if (reason === "end_turn") {
      this.emitCompactionBoundary();
      return;
    }
    if (!this.sessionId) return;
    void this.client
      .extNotification(
        POSTHOG_NOTIFICATIONS.STATUS,
        reason === "cancelled"
          ? {
              sessionId: this.sessionId,
              status: "compacting",
              isComplete: true,
            }
          : {
              sessionId: this.sessionId,
              status: "compacting_failed",
              ...(error ? { error } : {}),
            },
      )
      .catch(() => undefined);
  }

  /** Emit `_posthog/usage_update` so the host's token/cost UI fills. */
  private emitUsageExtNotification(params: unknown): void {
    if (!this.sessionId) return;
    const update = this.usage.ingest(params);
    if (!update) return;
    void this.client
      .extNotification(POSTHOG_NOTIFICATIONS.USAGE_UPDATE, {
        sessionId: this.sessionId,
        ...update,
      })
      .catch((err) => this.logger.warn("usage extNotification failed", err));
  }

  /** Deliver structured output (parsed from the final message) before resolving the turn. */
  private async finalizeTurn(reason: StopReason): Promise<void> {
    // Idempotent: claim synchronously (before any await) so a second finalize (e.g. an
    // error racing turn/completed) is a no-op and callbacks don't double-fire.
    const pending = this.turns.claim();
    if (!pending) return;
    // If the turn dies mid-compaction the boundary never fires, leaving isCompacting stuck
    // true (silently queuing later messages). Recover here.
    this.endCompaction(reason);
    const message = this.lastAgentMessage;
    // Per-turn usage is codex's own `tokenUsage.last` (not a reconstructed delta).
    const usage = this.usage.perTurnUsage();
    const contextUsed = this.usage.contextTokens();

    // Deliver structured output only on a clean end_turn — a cancelled/refused turn records nothing.
    if (
      reason === "end_turn" &&
      this.jsonSchema &&
      this.onStructuredOutput &&
      message
    ) {
      const parsed = parseStructuredOutput(message);
      if (parsed) {
        try {
          await this.onStructuredOutput(
            stripSyntheticNulls(parsed, this.jsonSchema),
          );
        } catch (err) {
          this.logger.warn("onStructuredOutput callback threw", { error: err });
        }
      } else {
        this.logger.warn(
          "Could not parse structured output from final message",
          {
            preview: message.slice(0, 200),
          },
        );
      }
    }
    if (this.willOfferPlanHandoff(reason)) {
      // Defer the canonical idle signal: the handoff (and a possible implementation
      // turn) keeps this prompt busy, and the cloud host treats turn_complete as
      // idle — emitting it now would flush queued prompts into the handoff.
      this.deferredTurnComplete = { usage };
      await this.emitUsageBreakdown(contextUsed);
    } else {
      await this.emitTurnCompleteSignal(reason, usage);
      await this.emitUsageBreakdown(contextUsed);
    }
    pending.resolve({
      stopReason: reason,
      ...(usage ? { usage } : {}),
    });
  }

  private async failTurn(error: Error, emitTurnComplete = true): Promise<void> {
    this.turns.markInterrupted();
    const pending = this.turns.claim();
    if (!pending) return;
    this.endCompaction("refusal", compactionFailureDetail(this.lastTurnError));
    const usage = this.usage.perTurnUsage();
    pending.reject(error);
    if (emitTurnComplete) {
      void this.emitTurnCompleteSignal("refusal", usage);
    }
    void this.emitUsageBreakdown(this.usage.contextTokens());
  }

  private deferFailedTurnFinalization(
    turnId: string | undefined,
    generation: number,
    terminalCause: string,
  ): void {
    setTimeout(() => {
      if (generation !== this.turns.currentGeneration) return;
      if (
        turnId &&
        this.turns.activeTurnId &&
        this.turns.activeTurnId !== turnId
      ) {
        return;
      }
      if (!this.turns.isPending) return;
      const saved = this.lastTurnError;
      // A saved cause bound to a different turn (e.g. a retry before a steer
      // rotated the id) is not this turn's cause; ignore it.
      const mismatched =
        saved?.turnId !== undefined &&
        turnId !== undefined &&
        saved.turnId !== turnId;
      const savedCause = saved && !mismatched ? saved.message : "";
      const cause = terminalCause || savedCause;
      const failure = this.classifiedTurnFailure(cause);
      if (this.claimRejectedReasoningTurn(cause)) {
        void this.failTurn(failure.error, false);
        return;
      }
      if (isRetryableUpstreamErrorClassification(failure.classification)) {
        void this.failTurn(failure.error, false);
        return;
      }
      this.refuseTurnWithMessage(describeFatalError(cause));
    }, 250);
  }

  private claimRejectedReasoningTurn(cause: string): boolean {
    if (
      this.rejectedReasoningTurn !== "armed" ||
      this.steering ||
      !isRejectedReasoningItemError(cause)
    ) {
      return false;
    }
    this.rejectedReasoningTurn = "rejected";
    return true;
  }

  private classifiedTurnFailure(message: string): {
    classification: ReturnType<typeof classifyAgentError>;
    error: RequestError;
  } {
    const classification = classifyAgentError(message);
    const usage = this.usage.perTurnUsage();
    return {
      classification,
      error: new RequestError(-32603, describeFatalError(message), {
        classification,
        result: sanitizeAgentErrorCause(message, classification),
        ...(classification === "upstream_rate_limited"
          ? { retryAfterMs: agentErrorRetryAfterMs(message) }
          : {}),
        madeProgress: this.turnMadeProgress,
        ...(usage ? { usage } : {}),
      }),
    };
  }

  private refuseTurnWithMessage(message: string): void {
    if (this.session.cancelled) return;
    this.turns.markInterrupted();
    const pending = this.turns.claim();
    if (!pending) return;
    this.broadcastAgentText(message);
    this.endCompaction("refusal");
    const usage = this.usage.perTurnUsage();
    void this.emitTurnCompleteSignal("refusal", usage);
    void this.emitUsageBreakdown(this.usage.contextTokens());
    pending.resolve({
      stopReason: "refusal",
      ...(usage ? { usage } : {}),
    });
  }

  /** Whether maybeOfferPlanImplementation will run for a turn that ended this way. */
  private willOfferPlanHandoff(reason: StopReason): boolean {
    return (
      reason === "end_turn" &&
      this.config.mode === "plan" &&
      !!this.planProposal &&
      !this.session.cancelled
    );
  }

  /** Emit the cloud idle signal `_posthog/turn_complete` (only with a taskRunId). */
  private async emitTurnCompleteSignal(
    reason: StopReason,
    usage: PromptResponse["usage"],
  ): Promise<void> {
    if (!this.sessionId || !this.taskRunId) return;
    await this.client
      .extNotification(
        POSTHOG_NOTIFICATIONS.TURN_COMPLETE,
        buildTurnCompleteParams(
          this.sessionId,
          reason,
          usage,
        ) as unknown as Record<string, unknown>,
      )
      .catch((err) =>
        this.logger.warn("turn_complete extNotification failed", err),
      );
  }

  /** Emit the `_posthog/usage_update` context breakdown for the host's token UI. */
  private async emitUsageBreakdown(
    contextUsed: number | undefined,
  ): Promise<void> {
    if (!this.sessionId || contextUsed === undefined) return;
    await this.client
      .extNotification(
        POSTHOG_NOTIFICATIONS.USAGE_UPDATE,
        buildUsageBreakdownParams(
          this.sessionId,
          this.usage.baselineBreakdown,
          contextUsed,
        ) as unknown as Record<string, unknown>,
      )
      .catch((err) =>
        this.logger.warn("usage breakdown extNotification failed", err),
      );
  }

  private handleServerClosed(): void {
    this.turns.fail(
      new Error("codex app-server exited before the turn completed"),
    );
  }

  /**
   * Sub-tool policy for a gated PostHog exec call. Codex's `approval_mode:
   * "prompt"` gates the whole exec tool, so this is where the configured regex
   * actually filters: non-matching sub-tools never prompt, and matching ones
   * stay hands-off in local auto/full-access modes (parity with the Claude
   * adapter's `!cloudMode && (auto || bypassPermissions)` branch). Cloud
   * sessions always relay matching sub-tools so AgentServer routes them by the
   * run's effective mode.
   */
  private shouldAutoAcceptPostHogExec(mcp: {
    server: string;
    tool: string;
    args: unknown;
  }): boolean {
    if (!isPostHogExecDescriptor({ server: mcp.server, tool: mcp.tool })) {
      return false;
    }
    const subTool = extractPostHogSubTool(mcp.args);
    if (
      !subTool ||
      !matchesPostHogExecPermission(subTool, this.posthogExecPermissionRegex)
    ) {
      return true;
    }
    return (
      this.environment !== "cloud" &&
      (this.config.mode === "auto" || this.config.mode === "full-access")
    );
  }

  private steerActiveTurn(text: string, purpose: string): void {
    const activeTurnId = this.turns.activeTurnId;
    if (!activeTurnId) return;
    void this.rpc
      .request<{ turnId?: string }>(APP_SERVER_METHODS.TURN_STEER, {
        threadId: this.threadId,
        input: toCodexInput([{ type: "text", text }]),
        expectedTurnId: activeTurnId,
      })
      // codex rotates the turn id on steer; adopt it or later
      // interrupts/steers target a dead turn.
      .then((res) => this.turns.onSteered(res?.turnId))
      .catch((err) => this.logger.warn(`turn/steer (${purpose}) failed`, err));
  }

  private shouldAutoAcceptMcpToolCall(mcp: {
    server: string;
    tool: string;
    args: unknown;
  }): boolean {
    const isHandsOffMode =
      this.config.mode === "auto" || this.config.mode === "full-access";
    const isRepositoryTool =
      mcp.server === LOCAL_TOOLS_MCP_NAME &&
      (mcp.tool === "list_repos" || mcp.tool === "clone_repo");
    return (
      (isHandsOffMode && isRepositoryTool) ||
      this.shouldAutoAcceptPostHogExec(mcp)
    );
  }

  /**
   * Server-initiated requests. Simple approvals resolve to a `{ decision }` envelope (a bare
   * string is rejected); richer ones (AskUserQuestion / permission profile / elicitation) go
   * to `handleServerRequest`. Whatever we return is sent back as the JSON-RPC result.
   */
  /** Codex forces memory-only storage in this mode, so no auth file is written. */
  private async loginWithChatgptAuthTokens(): Promise<void> {
    if (!this.chatgptAuthTokens) return;
    await this.rpc.request(APP_SERVER_METHODS.ACCOUNT_LOGIN_START, {
      type: "chatgptAuthTokens",
      accessToken: this.chatgptAuthTokens.accessToken,
      chatgptAccountId: this.chatgptAuthTokens.chatgptAccountId,
      chatgptPlanType: this.chatgptAuthTokens.chatgptPlanType,
    });
    this.logger.info("Codex signed in with the run's ChatGPT access token", {
      hasAccountId: Boolean(this.chatgptAuthTokens.chatgptAccountId),
      planType: this.chatgptAuthTokens.chatgptPlanType,
    });
  }

  private async handleChatgptAuthTokensRefresh(): Promise<ChatgptAuthTokens> {
    if (!this.refreshChatgptAuthTokens) {
      throw new Error("No ChatGPT token refresh is configured for this run.");
    }
    try {
      const tokens = await this.refreshChatgptAuthTokens();
      // Never include the cause: a token refresh error can carry the token.
      if (!tokens.accessToken) {
        throw new Error("PostHog returned no ChatGPT access token.");
      }
      return tokens;
    } catch (error) {
      this.chatgptAuthRefreshFailure =
        error instanceof Error ? error.message : String(error);
      throw error;
    }
  }

  private async handleApproval(
    method: string,
    params: unknown,
  ): Promise<unknown> {
    if (method === APP_SERVER_REQUESTS.CHATGPT_AUTH_TOKENS_REFRESH) {
      return await this.handleChatgptAuthTokensRefresh();
    }
    const richer = await handleServerRequest(method, params, this.client, {
      sessionId: this.sessionId,
      logger: this.logger,
      resolveMcpToolCall: (serverName) => this.mcp.byServer(serverName),
      shouldAutoAcceptMcpToolCall: (mcp) =>
        this.shouldAutoAcceptMcpToolCall(mcp),
      steerReason: (reason) => this.steerActiveTurn(reason, "cancel reason"),
    });
    if (richer.handled) {
      return richer.response;
    }
    if (
      method !== APP_SERVER_REQUESTS.COMMAND_APPROVAL &&
      method !== APP_SERVER_REQUESTS.FILE_CHANGE_APPROVAL
    ) {
      this.logger.warn("Unrecognized server request; declining", { method });
      return { decision: "decline" };
    }
    const isFileChange = method === APP_SERVER_REQUESTS.FILE_CHANGE_APPROVAL;
    const detail = params as ApprovalRequestDetail;
    // codex lists the decisions valid for this prompt. An "approve and remember"
    // decision is echoed back verbatim: either the string "acceptForSession" or the
    // acceptWithExecpolicyAmendment object carrying the proposed allowlist amendment.
    const availableDecisions = Array.isArray(detail.availableDecisions)
      ? detail.availableDecisions
      : [];
    const networkOptions = isFileChange
      ? []
      : networkApprovalOptions(availableDecisions);
    const offeredRememberDecision =
      availableDecisions.find(
        (d) =>
          !!d && typeof d === "object" && "acceptWithExecpolicyAmendment" in d,
      ) ?? availableDecisions.find((d) => d === "acceptForSession");
    // File-change approvals normally omit availableDecisions, but codex accepts the
    // session-scoped decision for them. If codex sends an explicit list, honor it.
    const rememberDecision: unknown =
      isFileChange && detail.availableDecisions === undefined
        ? "acceptForSession"
        : offeredRememberDecision;
    // Label the actual scope: an execpolicy amendment persists in the command
    // allowlist; acceptForSession (commands and file changes) lasts one session.
    const rememberLabel =
      typeof rememberDecision === "object"
        ? "Allow similar commands and don't ask again"
        : "Allow for the rest of this session";
    const title =
      detail.command ?? (isFileChange ? "Apply file changes" : "Run command");
    const toolCallId = detail.itemId ?? "codex-approval";
    // Codex has no MCP-specific approval; a known MCP call surfaces the real server/tool/args
    // so the host renders the proper MCP permission (incl. PostHog `exec` unwrapping).
    const mcp = this.mcp.byItemId(detail.itemId);
    if (
      shouldAutoAcceptLocalApproval({
        environment: this.environment,
        mode: this.config.mode,
        sandboxPolicy: this.sandboxPolicyForTurn(),
        method,
        detail,
        hasMcpToolCall: Boolean(mcp),
      })
    ) {
      return { decision: "accept" };
    }
    if (mcp && this.shouldAutoAcceptMcpToolCall(mcp)) {
      return { decision: "accept" };
    }
    // kind + content route plain command/file approvals to Execute/EditPermission (not the fallback).
    const toolCall = mcp
      ? {
          toolCallId,
          title,
          kind: "other" as const,
          rawInput: mcp.args,
          _meta: posthogToolMeta({
            toolName: mcpToolKey({ server: mcp.server, tool: mcp.tool }),
            mcp: { server: mcp.server, tool: mcp.tool },
          }),
        }
      : isFileChange
        ? {
            toolCallId,
            title,
            kind: "edit" as const,
            content: diffContent(detail.changes),
            locations: changePaths(detail.changes).map((path) => ({ path })),
          }
        : {
            toolCallId,
            title,
            kind: "execute" as const,
            content: detail.command
              ? [
                  {
                    type: "content" as const,
                    content: { type: "text" as const, text: detail.command },
                  },
                ]
              : undefined,
          };
    try {
      const response = await this.client.requestPermission({
        sessionId: this.sessionId,
        toolCall,
        options: [
          { optionId: "allow", name: "Allow", kind: "allow_once" },
          ...(rememberDecision
            ? [
                {
                  optionId: "allow_always",
                  name: rememberLabel,
                  kind: "allow_always" as const,
                },
              ]
            : []),
          ...networkOptions.map(({ option }) => option),
          { optionId: "reject", name: "Reject", kind: "reject_once" },
          {
            optionId: "reject_with_feedback",
            name: "No, and tell Codex what to do differently",
            kind: "reject_once",
            _meta: { customInput: true },
          },
        ],
      });
      if (response.outcome.outcome === "selected") {
        const selectedOptionId = response.outcome.optionId;
        const networkOption = networkOptions.find(
          ({ option }) => option.optionId === selectedOptionId,
        );
        if (networkOption) {
          return { decision: networkOption.decision };
        }
        if (response.outcome.optionId === "allow_always" && rememberDecision) {
          // Echo codex's "approve and remember" decision so it applies the proposed amendment.
          return { decision: rememberDecision };
        }
        if (response.outcome.optionId === "allow") {
          return { decision: "accept" };
        }
        if (response.outcome.optionId === "reject_with_feedback") {
          // codex's response has no feedback field, so decline and inject the guidance
          // into the running turn (as its TUI does: Denied + a follow-up message).
          const feedback = (response as { _meta?: { customInput?: unknown } })
            ._meta?.customInput;
          if (typeof feedback === "string" && feedback.trim()) {
            this.steerActiveTurn(feedback.trim(), "reject feedback");
          }
          return { decision: "decline" };
        }
      }
      // A cancel aborts codex's whole turn, so a refusal the model should act
      // on is a decline with its reason steered in.
      const reason = cancelReason(response);
      if (reason) {
        this.steerActiveTurn(reason, "cancel reason");
        return { decision: "decline" };
      }
      if (response.outcome.outcome === "cancelled") {
        return { decision: "cancel" };
      }
      return { decision: "decline" };
    } catch (err) {
      this.logger.warn("requestPermission failed; declining", err);
      return { decision: "decline" };
    }
  }
}

// BASELINE_TOKENS from codex-rs protocol.rs — the resident floor we can't attribute per-source.
const CODEX_BASELINE_TOKENS = 12000;

// The implementation kickoff message, matching codex's own TUI plan handoff.
const IMPLEMENT_PLAN_MESSAGE = "Implement the plan.";

/** codex `TurnStatus` → ACP `StopReason`: interrupted → cancel, failed → refusal, else end. */
function compactionFailureDetail(
  cause: { message: string } | undefined,
): string | undefined {
  const raw = cause?.message.trim();
  if (!raw) return undefined;
  return (rejectedRequestMessage(raw) ?? raw).slice(0, MAX_FATAL_CAUSE_LENGTH);
}

function mapTurnStopReason(status: string | undefined): StopReason {
  if (status === "interrupted") return "cancelled";
  if (status === "failed") return "refusal";
  return "end_turn";
}

function readNotificationThreadId(params: unknown): string | undefined {
  if (!params || typeof params !== "object") return undefined;
  const threadId = (params as { threadId?: unknown }).threadId;
  return typeof threadId === "string" ? threadId : undefined;
}

function subagentToolCallId(threadId: string, toolCallId: string): string {
  return `subagent:${threadId}:${toolCallId}`;
}

function isSubagentActivityNotification(
  notification: SessionNotification,
): notification is SessionNotification & {
  update: SessionNotification["update"] & {
    _meta?: Record<string, unknown>;
    toolCallId?: string;
  };
} {
  const { sessionUpdate } = notification.update;
  return (
    sessionUpdate === "agent_message_chunk" ||
    sessionUpdate === "agent_thought_chunk" ||
    sessionUpdate === "tool_call" ||
    sessionUpdate === "tool_call_update"
  );
}

/** The codex thread config override map: folds in MCP servers + makes extra workspace roots writable. Undefined when empty. */
function buildThreadConfig(
  mcpServers: ReturnType<typeof toCodexMcpServers>,
  additionalDirectories: string[] | undefined,
): Record<string, unknown> | undefined {
  const config: Record<string, unknown> = {};
  if (mcpServers) {
    config.mcp_servers = mcpServers;
  }
  if (additionalDirectories?.length) {
    config.sandbox_workspace_write = { writable_roots: additionalDirectories };
  }
  return Object.keys(config).length > 0 ? config : undefined;
}

/** Seed the context-breakdown baseline with the resident floor + the host's system prompt. */
function buildBaseline(
  meta: AppServerSessionMeta | undefined,
): ContextBreakdownBaseline {
  const baseline = emptyBaseline();
  baseline.systemPrompt =
    CODEX_BASELINE_TOKENS +
    estimateTokens(flattenSystemPrompt(meta?.systemPrompt));
  return baseline;
}

/** Flatten the host's systemPrompt (`string | { append }`) to a string (else "[object Object]"). */
function flattenSystemPrompt(
  systemPrompt: string | { append?: string } | undefined,
): string | undefined {
  if (typeof systemPrompt === "string") return systemPrompt || undefined;
  if (systemPrompt && typeof systemPrompt.append === "string") {
    return systemPrompt.append || undefined;
  }
  return undefined;
}

function mergeDeveloperInstructions(
  developerInstructions: string | undefined,
  systemPrompt: string | undefined,
): string {
  if (!developerInstructions) return systemPrompt ?? "";
  if (!systemPrompt || developerInstructions.includes(systemPrompt)) {
    return developerInstructions;
  }
  if (systemPrompt.includes(developerInstructions)) return systemPrompt;
  return `${developerInstructions}\n\n${systemPrompt}`;
}

function errorCode(error: unknown): unknown {
  return (error as { code?: unknown } | null)?.code;
}
