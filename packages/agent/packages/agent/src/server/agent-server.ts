import { createHash } from "node:crypto";
import { access, cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { dirname, isAbsolute, join, relative } from "node:path";
import { pathToFileURL } from "node:url";
import type {
  ContentBlock,
  PromptRequest,
  PromptResponse,
  RequestPermissionRequest,
  RequestPermissionResponse,
} from "@agentclientprotocol/sdk";
import {
  ClientSideConnection,
  ndJsonStream,
  PROTOCOL_VERSION,
  RequestError,
} from "@agentclientprotocol/sdk";
import { type ServerType, serve } from "@hono/node-server";
import {
  type AcpMcpServer,
  type Adapter,
  buildPrOutput,
  getErrorMessage,
  IDLE_RESUME_STOP_REASON,
  isIgnoredSkillPath,
  isSkillBundleArtifactMetadata,
  type McpServerConnection,
  type McpToolPolicy,
  mcpToolKey,
  mergePrUrls,
  parseMcpToolName,
  readMcpToolDescriptor,
  readPrUrls,
  sleepWithBackoff,
  toAcpMcpServers,
} from "@posthog/agent-contracts";
import { prependProductEngineerPrompt } from "@posthog/agent-contracts/product-engineer-prompt";
import {
  appendRichOutputPrompt,
  getProjectWebUrl,
} from "@posthog/agent-contracts/rich-output-prompt";
import {
  readStartupFailure,
  type StartupFailure,
} from "@posthog/agent-contracts/startup-failure";
import { execGh } from "@posthog/git/gh";
import {
  getGitlabCurrentUsername,
  getGitlabMergeRequest,
  isGitlabRun,
  parseGitlabMergeRequestUrl,
  parseGitlabRemoteProject,
  resolveGitlabClient,
} from "@posthog/git/gitlab";
import { getCurrentBranch, getRemoteUrl } from "@posthog/git/queries";
import { ghTokenEnv } from "@posthog/git/signed-commit";
import {
  AgentInstructionFiles,
  appendRepositoryConventionsForCodex,
} from "@posthog/harness/extensions/agent-instructions";
import {
  appendBenjaminGuidance,
  BENJAMIN_UPSTREAM_COMMIT,
  isBenjaminEnabled,
} from "@posthog/harness/extensions/benjamin";
import { resolveGithubToken } from "@posthog/harness/extensions/local-tools";
import {
  compilePostHogExecPermissionRegex,
  DEFAULT_POSTHOG_EXEC_PERMISSION_REGEX_SOURCE,
  extractPostHogSubTool,
  isPostHogExecDescriptor,
  matchesPostHogExecPermission,
} from "@posthog/harness/extensions/posthog-mcp-policy";
import { appendRtkGuidanceForCodex } from "@posthog/harness/extensions/rtk";
import {
  buildStoreSkillsInstructions,
  NO_STORE_SKILLS,
  type StoreSkillsListing,
  syncStoreSkills,
} from "@posthog/harness/extensions/skills-store";
import {
  buildAttachedSkillsPrompt,
  buildCompactionContinuationPrompt,
  buildInstalledSkillPrompt,
  CloudTaskPrompt,
  parseLocalSkillInvocation,
} from "@posthog/harness/extensions/task-system-prompt";
import { unzipSync } from "fflate";
import { Hono } from "hono";
import { z } from "zod";
import packageJson from "../../package.json" with { type: "json" };
import {
  POSTHOG_METHODS,
  POSTHOG_NOTIFICATIONS,
  type ProcessKilledParams,
  type SteerDeclineCause,
} from "../acp-extensions";
import {
  createAcpConnection,
  type InProcessAcpConnection,
} from "../adapters/acp-connection";
import {
  type McpToolApprovals,
  sanitizeMcpServerName,
  setAlwaysAskMcpServers,
} from "../adapters/claude/mcp/tool-metadata";
import type { InitializationPhase } from "../adapters/claude/session/initialization";
import {
  getSessionJsonlPath,
  hydrateSessionJsonl,
} from "../adapters/claude/session/jsonl-hydration";
import type { GatewayEnv } from "../adapters/claude/session/options";
import { codexKeyMatchesMcpServerName } from "../adapters/codex-app-server/mcp-config";
import type { ChatgptAuthTokens } from "../adapters/codex-app-server/spawn";
import { hasCodexThreadState } from "../adapters/codex-app-server/thread-state";
import { mergeUsage } from "../adapters/codex-app-server/usage-tracker";
import {
  type AgentErrorClassification,
  agentErrorRetryAfterMs,
  classifyAgentError,
  isPromptTooLongError,
  isRetryableUpstreamErrorClassification,
  sanitizeAgentErrorCause,
} from "../adapters/error-classification";
import { isSupportedReasoningEffort } from "../adapters/reasoning-effort";
import type { PermissionMode } from "../execution-mode";
import { DEFAULT_CODEX_MODEL, fetchGatewayModels } from "../gateway-models";
import { OtelRunTelemetry } from "../otel-telemetry";
import { configurePersistentAgentState } from "../persistent-agent-state";
import { CodexSubscriptionTokenError, PostHogAPIClient } from "../posthog-api";
import {
  findPrUrls,
  type OwnedBranch,
  parsePrRepository,
  wasCreatedByThisRun,
} from "../pr-url-detector";
import {
  formatConversationForResume,
  type ResumeState,
  resumeFromLog,
} from "../resume";
import type {
  ProductLaunchConfiguration,
  SessionBehavior,
} from "../sdk/product";
import { SessionLogWriter } from "../session-log-writer";
import type {
  AgentMode,
  DeviceInfo,
  LogLevel,
  Task,
  TaskRun,
  TaskRunArtifact,
  TaskRunState,
} from "../types";
import { resourceLink } from "../utils/acp-content";
import { attachmentFilePath, safeArtifactFileName } from "../utils/attachments";
import { withTimeout } from "../utils/common";
import { createEventIdSource } from "../utils/event-id";
import { Logger } from "../utils/logger";
import { redactSecrets, SecretEventRedactor } from "../utils/redact-secrets";
import { logAgentshRuntimeInfo } from "./agentsh-runtime";
import { AgentBootTracker } from "./boot-phases";
import {
  hiddenTextBlock,
  normalizeCloudPromptContent,
  promptBlocksToText,
} from "./cloud-prompt";
import {
  CodexSubscriptionTokenClient,
  codexSubscriptionRefreshFailureMessage,
} from "./codex-subscription-token";
import { ContextSelection, type HumanMessage } from "./context-selection";
import { CredentialRelay, CredentialRelayError } from "./credential-relay";
import {
  type EventStreamLoss,
  TaskRunEventStreamSender,
} from "./event-stream-sender";
import {
  buildGatewayEnv,
  codexAuthFromGatewayEnv,
  type GatewayEnvInput,
} from "./gateway-env";
import { type JwtPayload, JwtValidationError, validateJwt } from "./jwt";
import {
  codexConfigOverrides,
  readProductLaunch,
  readRunLaunch,
} from "./launch/run-launch";
import { assertRuntimeEnforcesRunPolicy } from "./launch/run-policy";
import { type McpRelayResponse, McpRelayServer } from "./mcp-relay-server";
import {
  CliProcessRegistry,
  isTaskRunSandbox,
  MemoryWatchdogWatcher,
} from "./memory-watchdog";
import {
  checkoutExistingPullRequest,
  type ExistingPrCheckoutResult,
} from "./pr-checkout";
import {
  appendClosingInstructions,
  openProductSession,
  readQuestionRequest,
  resolvePullRequestFooter,
} from "./product/session";
import { createRtkSavingsNotification } from "./rtk-savings";
import { RunUsageAccumulator, reportRunUsage, seedRunUsage } from "./run-usage";
import {
  type CredentialResponseParams,
  jsonRpcRequestSchema,
  validateCommandParams,
} from "./schemas";
import type { AgentServerConfig, ClaudeCodeConfig } from "./types";
import { upstreamTurnRetryDelayMs } from "./utils/upstream-turn-retry";
import { waitForFile } from "./wait-for-file";

const agentErrorClassificationSchema = z.enum([
  "upstream_stream_terminated",
  "upstream_connection_error",
  "upstream_timeout",
  "upstream_provider_failure",
  "upstream_rate_limited",
  "content_block_rejection",
  "turn_ended_without_response",
  "subscription_usage_limit",
  "task_spend_limit",
  "upstream_request_rejected",
  "agent_error",
]) satisfies z.ZodType<AgentErrorClassification>;

const INITIAL_TASK_RUN_REFRESH_TIMEOUT_MS = 5_000;

export const UPSTREAM_PROVIDER_FAILURE_MESSAGE =
  "The upstream AI provider failed to process the request. Please retry the task in a few minutes.";

type TurnFailureDisposition =
  | "terminal"
  | "recoverable"
  | "retryable_delivery"
  | "retryable_followup";

const errorWithClassificationSchema = z.object({
  data: z.object({
    classification: agentErrorClassificationSchema,
    // The adapter carries the app-server's own cause here, so the diagnostic
    // path can report it separately from the generic ACP display text.
    result: z.string().optional(),
    retryAfterMs: z.number().nonnegative().max(2_147_483_647).optional(),
    madeProgress: z.boolean().optional(),
    usage: z
      .object({
        inputTokens: z.number(),
        outputTokens: z.number(),
        cachedReadTokens: z.number().optional(),
        cachedWriteTokens: z.number().optional(),
        thoughtTokens: z.number().optional(),
        totalTokens: z.number(),
      })
      .optional(),
  }),
});

export const SSE_KEEPALIVE_INTERVAL_MS = 25_000;

const PENDING_ARTIFACT_MAX_ATTEMPTS = 4;
const PENDING_ARTIFACT_RETRY_DELAY_MS = 500;

// Approval states are best-effort; past this, tools load ungated rather than delay the run.
const MCP_TOOL_APPROVALS_TIMEOUT_MS = 5_000;

interface RelayedPermissionRequest {
  options: Array<{ kind: string; optionId: string; name?: string }>;
  toolCall?: Record<string, unknown> | null;
}

interface RelayedPermissionResponse {
  outcome: { outcome: "selected"; optionId: string };
  _meta?: Record<string, unknown>;
}

interface PermissionAnswer {
  response: RelayedPermissionResponse;
  /** The `/command` caller who answered; unset when the session settled it. */
  answeredByUserId?: number;
  /** Sent only when a person picks an approval that outlives the run; auto-responders omit it. */
  confirmPersistentApproval?: boolean;
}

function posthogBearerFrom(mcpServers: McpServerConnection[]): string {
  const posthog = toAcpMcpServers(mcpServers).find(
    (server) => server.name === "posthog" && "headers" in server,
  );
  const authorization =
    posthog && "headers" in posthog
      ? posthog.headers.find(
          (header) => header.name.toLowerCase() === "authorization",
        )?.value
      : undefined;
  return authorization?.startsWith("Bearer ") ? authorization.slice(7) : "";
}

function mcpToolApprovalsFrom(
  policies: Map<string, McpToolPolicy>,
): McpToolApprovals {
  return Object.fromEntries(
    [...policies].map(([key, policy]) => [key, policy.approvalState]),
  );
}

function mcpToolApprovalCancel(
  policy: McpToolPolicy,
  reason: string,
): RequestPermissionResponse {
  return {
    outcome: { outcome: "cancelled" },
    _meta: {
      message:
        `The ${policy.toolName} tool on ${policy.serverName} needs approval, and ${reason}. ` +
        "Do NOT retry; tell the user to approve it in PostHog under the MCP server's tool settings.",
    },
  };
}

export function codexProcessCwd(
  config: Pick<AgentServerConfig, "repositoryPath" | "repoReadyFile">,
): string {
  if (config.repoReadyFile) return "/tmp/workspace";
  return config.repositoryPath ?? "/tmp/workspace";
}

export function systemPromptAppendText(
  prompt: ClaudeCodeConfig["systemPrompt"],
): string {
  return (typeof prompt === "string" ? prompt : prompt?.append) ?? "";
}

export function buildCloudSessionSystemPrompt(
  cloudAppend: string,
  userPrompt: ClaudeCodeConfig["systemPrompt"],
  interactionOrigin?: string | null,
  projectUrl?: string | null,
): string | { append: string } {
  const prompt = [
    typeof userPrompt === "string" ? userPrompt : userPrompt?.append,
    cloudAppend,
  ]
    .filter(Boolean)
    .join("\n\n");
  const combinedPrompt = appendRichOutputPrompt(
    prependProductEngineerPrompt(prompt),
    interactionOrigin,
    projectUrl,
  );

  return typeof userPrompt === "string"
    ? combinedPrompt
    : { append: combinedPrompt };
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function describeFatalError(error: unknown): string {
  if (!(error instanceof Error)) return String(error);
  if (!(error instanceof RequestError)) return error.message;
  const data: unknown = error.data;
  const details =
    typeof data === "object" && data !== null && "details" in data
      ? data.details
      : data;
  if (typeof details === "string") {
    return details && details !== error.message
      ? `${error.message}: ${details}`
      : error.message;
  }
  if (
    details == null ||
    (typeof details === "object" && Object.keys(details).length === 0)
  ) {
    return error.message;
  }
  try {
    return `${error.message}: ${JSON.stringify(details)}`;
  } catch {
    return error.message;
  }
}

function budgetSnapshotFromUsageUpdate(
  message: unknown,
): Record<string, unknown> | undefined {
  if (typeof message !== "object" || message === null) return undefined;
  const { method, params } = message as {
    method?: unknown;
    params?: { budget?: unknown };
  };
  if (method !== POSTHOG_NOTIFICATIONS.USAGE_UPDATE) return undefined;
  const budget = params?.budget;
  return typeof budget === "object" && budget !== null
    ? (budget as Record<string, unknown>)
    : undefined;
}

export function isTurnCompleteNotification(message: unknown): boolean {
  return (
    typeof message === "object" &&
    message !== null &&
    (message as { method?: unknown }).method ===
      POSTHOG_NOTIFICATIONS.TURN_COMPLETE
  );
}

interface SseController {
  send: (data: unknown) => void;
  close: () => void;
}

interface ActiveSession {
  contextSelection: ContextSelection;
  cancellationVersion: number;
  payload: JwtPayload;
  acpSessionId: string;
  acpConnection: InProcessAcpConnection;
  clientConnection: ClientSideConnection;
  sseController: SseController | null;
  deviceInfo: DeviceInfo;
  logWriter: SessionLogWriter;
  /** Ships run telemetry (logs + spans) to PostHog; unset when the sandbox has no OTLP config */
  telemetry?: OtelRunTelemetry;
  /** Current permission mode, tracked for relay decisions */
  permissionMode: PermissionMode;
  /** Whether a desktop client has ever connected via SSE during this session */
  hasDesktopConnected: boolean;
  /** Meta the session was created with, reused when a retry needs a fresh session */
  sessionMeta: Record<string, unknown>;
}

interface InstalledSkillBundle {
  skillName: string;
  skillDefinition: string;
  contentSha256: string;
  skillRoot: string;
}

interface BuiltPrompt {
  humanMessage?: HumanMessage;
  prompt: ContentBlock[];
  meta?: Record<string, unknown>;
  messageId?: string;
}

export const PREWARMED_RESUME_IDLE_CAPABILITY = "prewarmedResumeIdle";
export const CLAUDE_SUBSCRIPTION_TOKEN_MISSING_MESSAGE =
  "The Claude token did not arrive. Open Desktop and check your token in Settings > Harness. Then start the task again.";
export const MESSAGE_DRIVEN_RESUME_CAPABILITY = "prewarmedResumeMessageDriven";
export const LAUNCH_BEFORE_REPO_READY_CAPABILITY = "launchBeforeRepoReady";

export interface PreparedInitialTaskMessage {
  taskRun: TaskRun;
  action: "wait" | "idle" | "resume" | "initial";
}

export const CODEX_SUBSCRIPTION_TOKEN_MISSING_MESSAGE =
  "This run could not get a ChatGPT token. Open Desktop, go to Settings > Harness, and connect your ChatGPT account again. Then start the task again.";

/** How a run that cannot get its plan credential reports the failure, per adapter. */
const SUBSCRIPTION_TOKEN_FAILURE = {
  claude: {
    phase: "credential_relay",
    message: CLAUDE_SUBSCRIPTION_TOKEN_MISSING_MESSAGE,
  },
  codex: {
    phase: "subscription_token",
    message: CODEX_SUBSCRIPTION_TOKEN_MISSING_MESSAGE,
  },
} as const;

function hiddenPromptBlock(block: ContentBlock): ContentBlock {
  const meta = block._meta as
    | { ui?: Record<string, unknown>; [key: string]: unknown }
    | undefined;
  return {
    ...block,
    _meta: { ...meta, ui: { ...meta?.ui, hidden: true } },
  } as ContentBlock;
}

function compactionFailed(result: PromptResponse): boolean {
  return (
    (result._meta as { compactionFailed?: unknown } | undefined)
      ?.compactionFailed === true
  );
}

function isManualCompactPrompt(prompt: ContentBlock[]): boolean {
  return /^\/compact(?:\s|$)/.test(promptBlocksToText(prompt).trimStart());
}

/** True when the agent implements `/clear` and honours the conversation-cleared boundary. */
function extractConversationClearCapability(result: unknown): boolean {
  return (
    (
      result as {
        agentCapabilities?: {
          _meta?: { posthog?: { conversationClear?: unknown } };
        };
      }
    )?.agentCapabilities?._meta?.posthog?.conversationClear === true
  );
}

function extractSteeringCapability(result: unknown): string | undefined {
  const steering = (
    result as {
      agentCapabilities?: { _meta?: { posthog?: { steering?: unknown } } };
    }
  )?.agentCapabilities?._meta?.posthog?.steering;
  return typeof steering === "string" ? steering : undefined;
}

interface LocalSkillPromptContext {
  /** Set when the message is a bare `/skill` invocation the adapter should strip. */
  skillName?: string;
  context: string;
}

type SteerDeclineReason =
  | "startup_turn"
  | "no_active_turn"
  | "adapter_rejected"
  | `adapter_${SteerDeclineCause}`;

// Prompt block we hand the agent when the user attached files but we could not
// load any of them into the session (missing from the run manifest, no storage
// path, etc.). Without this the caller falls back to the bare task description —
// e.g. "Attached files: pasted-text.txt" — which points the agent at files it
// was never given and makes it hunt the filesystem in vain. Be explicit instead.
function buildMissingAttachmentNotice(count: number): string {
  const subject = count === 1 ? "A file" : `${count} files`;
  const pronoun = count === 1 ? "it" : "they";
  const noun = count === 1 ? "attachment" : "attachments";
  return (
    `${subject} the user attached to this message could not be loaded into the session, ` +
    `so ${pronoun} are unavailable here. Do not guess at the contents. Tell the user the ` +
    `${noun} didn't come through, and ask them to paste the text directly or send ${pronoun} again.`
  );
}

interface PrAttribution {
  createdAt: string | null;
  author: string | null;
  headRefName: string | null;
  isCrossRepository: boolean | null;
}

const GITHUB_REMOTE_REGEX = /github\.com[:/]([^/\s]+\/[^/\s]+?)(?:\.git)?\/?$/i;

// `owner/name` for a GitHub remote, or the full project path for a gitlab.com
// remote, lowercased to match `parsePrRepository`.
export function parseRemoteRepository(
  remoteUrl: string | null | undefined,
): string | null {
  if (!remoteUrl) return null;
  const match = GITHUB_REMOTE_REGEX.exec(remoteUrl.trim());
  if (match) return match[1].toLowerCase();
  return parseGitlabRemoteProject(remoteUrl)?.toLowerCase() ?? null;
}

// Branches the run has pushed, as recorded on its task run by signed commits
// (`output.head_branches`, per repository) and by the branch sync
// (`output.head_branch`, repository unknown). This is what proves ownership when
// the agent-server has no checkout of its own, as in no-repository mode.
export function ownedBranchesFromOutput(
  output: Record<string, unknown> | null | undefined,
): OwnedBranch[] {
  if (!output) return [];
  const owned: OwnedBranch[] = [];
  const listed = output.head_branches;
  if (Array.isArray(listed)) {
    for (const entry of listed) {
      if (!entry || typeof entry !== "object") continue;
      const { repository, branch } = entry as {
        repository?: unknown;
        branch?: unknown;
      };
      if (typeof branch !== "string" || !branch) continue;
      owned.push({
        repository:
          typeof repository === "string" && repository
            ? repository.trim().toLowerCase()
            : null,
        branch,
      });
    }
  }
  if (typeof output.head_branch === "string" && output.head_branch) {
    owned.push({ repository: null, branch: output.head_branch });
  }
  return owned;
}

export class AgentServer {
  private config: AgentServerConfig;
  private sessionReadyBootMs?: number;
  private sessionInitMs?: number;
  private httpReadyBootMs?: number;
  private commandDispatchedRunId?: string;
  private barrierReleasedAtMs?: number;
  private repoReadyTimeoutMs = 40 * 60_000;
  private bootTracker: AgentBootTracker;
  private logger: Logger;
  private server: ServerType | null = null;
  private session: ActiveSession | null = null;
  private app: Hono;
  private posthogAPI: PostHogAPIClient;
  // Keyed by the sanitized `mcp__<server>__<tool>` name the SDK reports in permission requests.
  private mcpToolPolicies = new Map<string, McpToolPolicy>();
  private refreshSessionGeneration = 0;
  private runningSessionRefresh: Promise<unknown> = Promise.resolve();
  private supersedeWaitingRefresh: (() => void) | undefined;
  private readonly closingSessions = new WeakSet<ActiveSession>();
  private contextSelectionAPI: PostHogAPIClient;
  private contextSelectionApiKey: string;
  private eventStreamSender: TaskRunEventStreamSender | null = null;
  private readonly nextEventId = createEventIdSource();
  private rtkSavingsAttempted = false;
  private questionAwaitingReply = false;
  private adapterEmittedTurnComplete = false;
  private suppressAdapterTurnComplete = false;
  private readonly cancelledStartupSessions = new WeakSet<ActiveSession>();
  private readonly upstreamRetryControllers = new WeakMap<
    ActiveSession,
    AbortController
  >();
  private readonly upstreamRetryReports = new WeakMap<
    ActiveSession,
    Promise<void>
  >();
  private runUsage = new RunUsageAccumulator();
  private runUsageRunId: string | null = null;
  private detectedPrUrl: string | null = null;
  private stampedRunTraceId: string | null = null;
  private productSession: SessionBehavior = {};
  private productLaunch: ProductLaunchConfiguration;
  private taskRepositories: string[] = [];
  // Reset per session. `evaluatedPrUrls` dedupes per URL; `prAttributionChain` serializes
  // attributions so the most recently created PR in a run wins.
  private readonly evaluatedPrUrls = new Set<string>();
  private prAttributionChain: Promise<void> = Promise.resolve();
  private lastReportedBranch: string | null = null;
  private resumeState: ResumeState | null = null;
  private nativeResume: { sessionId: string; warm: boolean } | null = null;
  private oversizedResumeRetried = false;
  // Prewarmed runs boot before the user's first message exists, so boot-time
  // CLI flags can't carry the user's choice. Those settings are read from the
  // run's state when the first message arrives (see resolveActivationSettings).
  private prewarmedRun = false;
  private prewarmedStartupTurnPending = false;
  private storeSkills: StoreSkillsListing = NO_STORE_SKILLS;
  private storeSkillsActivationResolved = false;
  private agentInstructions: string | null = null;
  private autoPublishStateResolved = false;
  private warmReasoningEffortResolved = false;
  private installedSkillBundles = new Set<string>();
  private installedSkillBundleInfo = new Map<string, InstalledSkillBundle>();
  private installingSkillBundles = new Map<string, Promise<void>>();
  // Guards against concurrent session initialization. autoInitializeSession() and
  // the GET /events SSE handler can both call initializeSession() — the SSE connection
  // often arrives while newSession() is still awaited (this.session is still null),
  // causing a second session to be created and duplicate Slack messages to be sent.
  private initializationPromise: Promise<void> | null = null;
  private readonly shutdownController = new AbortController();
  private initializingConnection: ReturnType<
    typeof createAcpConnection
  > | null = null;
  private initializationFailureCode: string | undefined;
  private startupFailure: StartupFailure | undefined;
  private initializationPhase: InitializationPhase | undefined;
  private initializingSseController: SseController | null = null;
  private initializingTelemetry: OtelRunTelemetry | undefined;
  private pendingEvents: Record<string, unknown>[] = [];
  private eventRedactor = new SecretEventRedactor();
  /** ACP notifications emitted by newSession/resumeSession before this.session is assigned. */
  private preSessionEvents: Record<string, unknown>[] = [];
  private deliveredMessageIds = new Set<string>();
  private pendingCompactContinuationMessageIds = new Set<string>();
  private inFlightMessageDeliveries = new Map<string, Promise<unknown>>();
  private activeOwnedTurnCount = 0;
  private activeStartupTurnCount = 0;
  private readonly retryWrappedSessionDepth = new WeakMap<
    ActiveSession,
    number
  >();
  // Normal follow-ups own turns in arrival order. Explicit steering bypasses
  // this tail so it can still reach the active adapter turn immediately.
  private nonSteerDeliveryTail: Promise<void> = Promise.resolve();
  private pendingPermissions = new Map<
    string,
    {
      resolve: (answer: PermissionAnswer) => void;
      toolCallId?: string;
      optionIds: Set<string>;
      /**
       * Question responses carry synthetic `option_<idx>`/submit ids built by
       * the client from the question `_meta`, not from the relayed options, so
       * the offered-option check must not apply to them.
       */
      validateOptionIds: boolean;
    }
  >();
  private readonly posthogExecPermissionRegex: RegExp;
  private readonly posthogExecPermissionRegexSource: string;
  private mcpRelayServer: McpRelayServer | null = null;
  private memoryWatchdogWatcher: MemoryWatchdogWatcher | null = null;
  private pendingProcessKills: ProcessKilledParams[] = [];
  private readonly cliProcesses = new CliProcessRegistry(process.env);
  private codexTokenClient: CodexSubscriptionTokenClient | null = null;
  private readonly credentialRelay = new CredentialRelay({
    emitEvent: (event) => this.broadcastEvent(event),
  });

  /**
   * Start loopback relay endpoints for the run's designated desktop-only MCP
   * servers and return their session mcpServers entries. No designations →
   * no relay server, no entries.
   */
  private async startMcpRelayServer(): Promise<McpServerConnection[]> {
    const names = this.config.relayMcpServers ?? [];
    if (names.length === 0) return [];
    if (!this.mcpRelayServer) {
      this.mcpRelayServer = new McpRelayServer({
        servers: names,
        emitEvent: (event) => this.broadcastEvent(event),
        hasReachableClient: () => this.hasReachableClient(),
        logger: this.logger,
      });
      await this.mcpRelayServer.start();
      // Relayed tools execute on the user's machine — always ask.
      setAlwaysAskMcpServers(names);
    }
    return this.mcpRelayServer.mcpServers;
  }

  private async loadMcpToolPolicies(
    servers: McpServerConnection[],
    previous: Map<string, McpToolPolicy> = new Map(),
  ): Promise<Map<string, McpToolPolicy>> {
    const { policies, failedServers } =
      await this.posthogAPI.getMcpRuntimeConfiguration(
        servers,
        AbortSignal.timeout(MCP_TOOL_APPROVALS_TIMEOUT_MS),
      );
    if (failedServers.length > 0) {
      this.logger.warn("Failed to load MCP tool approval states", {
        servers: failedServers.map(({ name }) => name),
      });
    }
    // A failed fetch keeps the installation's last loaded states, so a refresh
    // blip does not drop its prompts. Matching by installation id lets a
    // replaced connection with the same name still reset.
    const failedInstallationIds = new Set(
      failedServers.map(({ installationId }) => installationId),
    );
    const carriedPolicies = [...previous.values()].filter((policy) =>
      failedInstallationIds.has(policy.installationId),
    );
    // Two installations whose names sanitize alike are indistinguishable to the
    // SDK, so leave them ungated rather than approve the wrong one.
    const ambiguousKeys = new Set<string>();
    const policiesByKey = new Map<string, McpToolPolicy>();
    for (const policy of [...policies, ...carriedPolicies]) {
      const key = mcpToolKey({
        server: sanitizeMcpServerName(policy.serverName),
        tool: sanitizeMcpServerName(policy.toolName),
      });
      if (policiesByKey.has(key)) ambiguousKeys.add(key);
      policiesByKey.set(key, policy);
    }
    for (const key of ambiguousKeys) policiesByKey.delete(key);
    if (ambiguousKeys.size > 0) {
      this.logger.warn("Skipping ambiguous MCP tool approval keys", {
        keys: [...ambiguousKeys],
      });
    }
    return policiesByKey;
  }

  private applyMcpToolPolicies(
    policies: Map<string, McpToolPolicy>,
  ): McpToolApprovals {
    this.mcpToolPolicies = policies;
    return mcpToolApprovalsFrom(policies);
  }

  private needsApprovalMcpTool(
    params: RequestPermissionRequest,
  ): McpToolPolicy | undefined {
    const descriptor = this.readPermissionMcpDescriptor(params);
    if (!descriptor) return undefined;
    const policy = this.mcpToolPolicies.get(mcpToolKey(descriptor));
    return policy?.approvalState === "needs_approval" ? policy : undefined;
  }

  private detachSseController(controller: SseController): void {
    if (this.initializingSseController === controller) {
      this.initializingSseController = null;
    }
    if (this.session?.sseController === controller) {
      this.session.sseController = null;
    }
  }

  private emitConsoleLog = (
    level: LogLevel,
    _scope: string,
    message: string,
    data?: unknown,
  ): void => {
    if (!this.session) return;

    const formatted =
      data !== undefined ? `${message} ${JSON.stringify(data)}` : message;

    this.broadcastAndPersistNotification({
      jsonrpc: "2.0",
      method: POSTHOG_NOTIFICATIONS.CONSOLE,
      params: { level, message: formatted },
    });
  };

  private createLogger(prefix: string): Logger {
    return new Logger({
      debug: true,
      level: this.config.logLevel ?? "debug",
      format: this.config.logFormat,
      prefix,
    });
  }

  constructor(config: AgentServerConfig) {
    this.config = config;
    this.productLaunch = {
      taskId: config.taskId,
      runId: config.runId,
      launchOptions: {},
    };
    this.bootTracker = new AgentBootTracker(
      config.runId,
      undefined,
      config.launcherToProcessMs,
    );
    this.posthogExecPermissionRegexSource =
      config.posthogExecPermissionRegex ??
      DEFAULT_POSTHOG_EXEC_PERMISSION_REGEX_SOURCE;
    this.posthogExecPermissionRegex = compilePostHogExecPermissionRegex(
      this.posthogExecPermissionRegexSource,
    );
    this.logger = this.createLogger("[AgentServer]");
    this.posthogAPI = new PostHogAPIClient({
      apiUrl: config.apiUrl,
      projectId: config.projectId,
      getApiKey: () => config.apiKey,
      userAgent: `posthog/cloud.hog.dev; version: ${config.version ?? packageJson.version}`,
    });
    this.contextSelectionApiKey = config.apiKey;
    this.contextSelectionAPI = new PostHogAPIClient({
      apiUrl: config.apiUrl,
      projectId: config.projectId,
      getApiKey: () => this.contextSelectionApiKey,
      userAgent: `posthog/cloud.hog.dev; version: ${config.version ?? packageJson.version}`,
    });
    if (config.eventIngestToken) {
      this.eventStreamSender = new TaskRunEventStreamSender({
        apiUrl: config.apiUrl,
        eventIngestBaseUrl: config.eventIngestBaseUrl,
        keepProxyStreamOpen: config.eventIngestKeepStreamOpen,
        projectId: config.projectId,
        taskId: config.taskId,
        runId: config.runId,
        token: config.eventIngestToken,
        logger: this.logger.child("EventIngest"),
        streamWindowMs: config.eventIngestStreamWindowMs,
        onEventLoss: (loss) => this.recordEventStreamLoss(loss),
      });
    }
    this.app = this.createApp();
  }

  private recordEventStreamLoss(loss: EventStreamLoss): void {
    const telemetry = this.session?.telemetry ?? this.initializingTelemetry;
    telemetry?.append(this.session?.payload.run_id ?? this.config.runId, {
      type: "notification",
      timestamp: new Date().toISOString(),
      notification: {
        jsonrpc: "2.0",
        method: POSTHOG_NOTIFICATIONS.EVENT_STREAM_LOSS,
        params: { ...loss },
      },
    });
  }

  private getRuntimeAdapter(): Adapter {
    return this.config.runtimeAdapter ?? "claude";
  }

  private getEffectiveMode(payload: JwtPayload): AgentMode {
    return payload.mode ?? this.config.mode;
  }

  /**
   * Ships run telemetry to PostHog when the sandbox provides an OTLP endpoint
   * + token (POSTHOG_AGENT_OTEL_LOGS_URL/_TOKEN): metadata log records, plus an
   * APM trace per run when POSTHOG_AGENT_OTEL_TRACES_URL is also set. Resource
   * attributes carry the run/user identifiers so cloud runs are filterable per
   * user, task, and run in the Logs UI. Returns undefined when unconfigured or
   * on failure — telemetry must never block session startup.
   */
  private createRunTelemetry(
    payload: JwtPayload,
    deviceInfo: DeviceInfo,
    adapter: "claude" | "codex",
  ): OtelRunTelemetry | undefined {
    const { otelLogsUrl, otelLogsToken } = this.config;
    if (!otelLogsUrl || !otelLogsToken) return undefined;
    try {
      return new OtelRunTelemetry(
        {
          url: otelLogsUrl,
          token: otelLogsToken,
          tracesUrl: this.config.otelTracesUrl,
        },
        {
          taskId: payload.task_id,
          runId: payload.run_id,
          deviceType: deviceInfo.type,
          teamId: payload.team_id,
          userId: payload.user_id,
          distinctId: payload.distinct_id,
          adapter,
          mode: this.getEffectiveMode(payload),
          agentVersion: this.config.version ?? packageJson.version,
        },
        new Logger({
          debug: false,
          format: this.config.logFormat,
          prefix: "[OtelRunTelemetry]",
        }),
      );
    } catch (error) {
      this.logger.warn("Failed to initialize OTel run telemetry", error);
      return undefined;
    }
  }

  private getSessionPermissionMode(): PermissionMode {
    if (this.session?.permissionMode) {
      return this.session.permissionMode;
    }

    return this.getRuntimeAdapter() === "codex" ? "auto" : "default";
  }

  // A direct SSE viewer or an active durable event stream both count: the
  // desktop reads the durable stream through the agent-proxy without ever
  // connecting to the sandbox, so requiring hasDesktopConnected alone would
  // 503/auto-deny every relayed request and permission prompt.
  private hasReachableClient(): boolean {
    return (
      Boolean(this.session?.hasDesktopConnected) ||
      this.eventStreamSender !== null
    );
  }

  private shouldRelayPermissionToClient(mode: PermissionMode): boolean {
    // "plan" relays like "read-only" (look-don't-touch): escalations need a human
    // veto, not silent auto-approval.
    return (
      mode === "default" ||
      mode === "read-only" ||
      mode === "plan" ||
      // codex relays every approval, so relaying "auto" prompts for what it runs unattended.
      (mode === "auto" && this.getRuntimeAdapter() !== "codex")
    );
  }

  private createApp(): Hono {
    const app = new Hono();

    app.get("/health", (c) => {
      const boot = this.bootTracker.snapshot();
      return c.json({
        status: "ok",
        hasSession: !!this.session,
        readiness: boot.state,
        initializationPhase: this.initializationPhase,
        failureCode: this.initializationFailureCode,
        startupFailure: this.startupFailure,
        runId: this.config.runId,
        bootMs: this.sessionReadyBootMs,
        sessionInitMs: this.sessionInitMs,
        boot,
        capabilities: [
          PREWARMED_RESUME_IDLE_CAPABILITY,
          MESSAGE_DRIVEN_RESUME_CAPABILITY,
          LAUNCH_BEFORE_REPO_READY_CAPABILITY,
        ],
      });
    });

    app.get("/events", async (c) => {
      let payload: JwtPayload;

      try {
        payload = this.authenticateRequest(c.req.header.bind(c.req));
      } catch (error) {
        return c.json(
          {
            error:
              error instanceof JwtValidationError
                ? error.message
                : "Invalid token",
            code:
              error instanceof JwtValidationError
                ? error.code
                : "invalid_token",
          },
          401,
        );
      }

      if (!this.isConfiguredRun(payload)) {
        return c.json({ error: "Token does not match this task run" }, 403);
      }

      let keepaliveInterval: ReturnType<typeof setInterval> | null = null;
      const clearKeepalive = (): void => {
        if (keepaliveInterval) {
          clearInterval(keepaliveInterval);
          keepaliveInterval = null;
        }
      };

      let sseController: SseController | null = null;
      const stream = new ReadableStream({
        start: async (controller) => {
          const encoder = new TextEncoder();
          const detachCurrentSseController = (): void => {
            if (sseController) {
              this.detachSseController(sseController);
            }
          };
          const enqueueSseFrame = (frame: string): void => {
            try {
              controller.enqueue(encoder.encode(frame));
            } catch {
              clearKeepalive();
              detachCurrentSseController();
            }
          };

          sseController = {
            send: (data: unknown) => {
              enqueueSseFrame(`data: ${JSON.stringify(data)}\n\n`);
            },
            close: () => {
              try {
                clearKeepalive();
                controller.close();
              } catch {
                detachCurrentSseController();
              }
            },
          };

          keepaliveInterval = setInterval(() => {
            enqueueSseFrame(": keepalive\n\n");
          }, SSE_KEEPALIVE_INTERVAL_MS);

          try {
            if (
              !this.session ||
              this.session.payload.run_id !== payload.run_id
            ) {
              await this.initializeSession(payload, sseController);
            } else {
              this.session.sseController = sseController;
              this.session.hasDesktopConnected = true;
              this.replayPendingEvents();
            }

            this.sendSseEvent(sseController, {
              type: "connected",
              run_id: payload.run_id,
            });
          } catch (error) {
            clearKeepalive();
            throw error;
          }
        },
        cancel: () => {
          clearKeepalive();
          this.logger.debug("SSE connection closed");
          if (sseController) this.detachSseController(sseController);
        },
      });

      return new Response(stream, {
        headers: {
          "Content-Type": "text/event-stream",
          "Cache-Control": "no-cache",
          Connection: "keep-alive",
        },
      });
    });

    app.post("/command", async (c) => {
      let payload: JwtPayload;

      try {
        payload = this.authenticateRequest(c.req.header.bind(c.req));
      } catch (error) {
        return c.json(
          {
            error:
              error instanceof JwtValidationError
                ? error.message
                : "Invalid token",
          },
          401,
        );
      }

      if (!this.isConfiguredRun(payload)) {
        return c.json({ error: "No active session for this run" }, 400);
      }

      const rawBody = await c.req.json().catch(() => null);
      const parseResult = jsonRpcRequestSchema.safeParse(rawBody);

      if (!parseResult.success) {
        return c.json({ error: "Invalid JSON-RPC request" }, 400);
      }

      const command = parseResult.data;
      const isCredentialResponse =
        command.method === "credential_response" ||
        command.method === "posthog/credential_response" ||
        command.method === POSTHOG_NOTIFICATIONS.CREDENTIAL_RESPONSE;
      if (!isCredentialResponse && !this.session) {
        return c.json({ error: "No active session for this run" }, 400);
      }
      const paramsValidation = validateCommandParams(
        command.method,
        command.params ?? {},
      );

      if (!paramsValidation.success) {
        return c.json(
          {
            jsonrpc: "2.0",
            id: command.id,
            error: {
              code: -32602,
              message: paramsValidation.error,
            },
          },
          200,
        );
      }

      try {
        const result = isCredentialResponse
          ? this.resolveCredentialResponse(
              paramsValidation.data as CredentialResponseParams,
            )
          : await this.executeCommand(
              command.method,
              command.params ?? {},
              payload,
            );
        return c.json({
          jsonrpc: "2.0",
          id: command.id,
          result,
        });
      } catch (error) {
        return c.json({
          jsonrpc: "2.0",
          id: command.id,
          error: {
            code: -32000,
            message: error instanceof Error ? error.message : "Unknown error",
          },
        });
      }
    });

    app.notFound((c) => {
      return c.json({ error: "Not found" }, 404);
    });

    return app;
  }

  async start(): Promise<void> {
    if (this.config.agentStateDir) {
      await configurePersistentAgentState(this.config.agentStateDir);
    }

    await new Promise<void>((resolve) => {
      this.server = serve(
        {
          fetch: this.app.fetch,
          port: this.config.port,
        },
        () => {
          this.httpReadyBootMs = Math.round(process.uptime() * 1000);
          this.bootTracker.markHttpReady(this.httpReadyBootMs);
          this.logger.debug(
            `HTTP server listening on port ${this.config.port}`,
            { bootMs: this.httpReadyBootMs },
          );
          resolve();
        },
      );
    });

    await this.startMemoryWatchdogWatcher();
    try {
      await this.autoInitializeSession();
    } catch (error) {
      if (!this.startupFailure) throw error;
    }
  }

  private async startMemoryWatchdogWatcher(): Promise<void> {
    if (!isTaskRunSandbox(process.env) || this.memoryWatchdogWatcher) return;
    const watcher = new MemoryWatchdogWatcher({
      onProcessKilled: (params) => this.emitProcessKilled(params),
      logger: this.logger,
    });
    if (await watcher.start()) {
      this.memoryWatchdogWatcher = watcher;
    }
  }

  private emitProcessKilled(params: ProcessKilledParams): void {
    const notification = {
      jsonrpc: "2.0",
      method: POSTHOG_NOTIFICATIONS.PROCESS_KILLED,
      params,
    };
    if (this.session) {
      this.broadcastAndPersistNotification(notification);
      return;
    }
    this.pendingProcessKills.push(params);
  }

  private flushPendingProcessKills(): void {
    if (!this.session || this.pendingProcessKills.length === 0) return;
    const kills = this.pendingProcessKills;
    this.pendingProcessKills = [];
    for (const params of kills) {
      this.broadcastAndPersistNotification({
        jsonrpc: "2.0",
        method: POSTHOG_NOTIFICATIONS.PROCESS_KILLED,
        params,
      });
    }
  }

  private async loadResumeState(
    taskId: string,
    resumeRunId: string,
    currentRunId: string,
  ): Promise<void> {
    this.logger.debug("Loading resume state", { resumeRunId, currentRunId });
    try {
      this.resumeState = await resumeFromLog({
        taskId,
        runId: resumeRunId,
        repositoryPath: this.config.repositoryPath,
        apiClient: this.posthogAPI,
        logger: this.createLogger("[Resume]"),
      });
      if (this.session?.payload.run_id === currentRunId) {
        this.session.contextSelection.resetHistory(
          formatConversationForResume(this.resumeState.conversation),
          this.resumeState.injectedReferences,
        );
      }
      this.logger.debug("Resume state loaded", {
        conversationTurns: this.resumeState.conversation.length,
        logEntries: this.resumeState.logEntryCount,
      });
    } catch (error) {
      this.logger.debug("Failed to load resume state, starting fresh", {
        error,
      });
      this.resumeState = null;
    }
  }

  private async prepareNativeResume(
    payload: JwtPayload,
    posthogAPI: PostHogAPIClient,
    preTaskRun: TaskRun | null,
    runtimeAdapter: Adapter,
    cwd: string,
    permissionMode: PermissionMode,
  ): Promise<{ sessionId: string; warm: boolean } | null> {
    const resumeRunId = this.getResumeRunId(preTaskRun);
    if (!resumeRunId) return null;

    if (!this.resumeState) {
      await this.loadResumeState(payload.task_id, resumeRunId, payload.run_id);
    }

    const priorSessionId = this.resumeState?.sessionId ?? null;
    if (!priorSessionId) {
      this.logger.debug("No prior session id; using summary resume fallback", {
        resumeRunId,
      });
      return null;
    }

    if (runtimeAdapter === "codex") {
      // Codex owns thread persistence in CODEX_HOME (the ACP sessionId is the
      // codex thread id). The rollout only survives a snapshot restart — there
      // is no cold hydration equivalent, so a fresh sandbox keeps the summary
      // fallback while a warm one resumes the thread natively via thread/resume.
      if (!(await hasCodexThreadState(priorSessionId))) {
        this.logger.debug(
          "No codex thread state on disk; using summary resume fallback",
          { resumeRunId, priorSessionId },
        );
        return null;
      }
      this.logger.debug("Native codex resume prepared", { priorSessionId });
      return { sessionId: priorSessionId, warm: true };
    }

    let warm = false;
    try {
      await access(getSessionJsonlPath(priorSessionId, cwd));
      warm = true;
    } catch {
      warm = false;
    }

    try {
      const { hasSession } = await hydrateSessionJsonl({
        sessionId: priorSessionId,
        cwd,
        taskId: payload.task_id,
        runId: resumeRunId,
        model: this.config.model,
        permissionMode,
        posthogAPI,
        log: {
          info: (msg, data) => this.logger.debug(msg, data),
          warn: (msg, data) => this.logger.warn(msg, data),
        },
      });
      if (!hasSession) {
        this.logger.debug(
          "No session JSONL to resume; using summary fallback",
          {
            resumeRunId,
            priorSessionId,
          },
        );
        return null;
      }
    } catch (error) {
      this.logger.warn(
        "Session JSONL hydration failed; using summary fallback",
        {
          priorSessionId,
          error: error instanceof Error ? error.message : String(error),
        },
      );
      return null;
    }

    this.logger.debug("Native resume prepared", { priorSessionId, warm });
    return { sessionId: priorSessionId, warm };
  }

  private getNativeGoalForFreshSession(
    runtimeAdapter: Adapter,
  ): ResumeState["nativeGoal"] {
    if (runtimeAdapter !== "codex") return undefined;
    return this.resumeState?.nativeGoal;
  }

  private async cleanupInitializingConnection(): Promise<void> {
    const connection = this.initializingConnection;
    await withTimeout(connection?.cleanup() ?? Promise.resolve(), 5_000);
  }

  async stop(): Promise<void> {
    this.logger.debug("Stopping agent server...");
    this.shutdownController.abort(new CredentialRelayError("cancelled"));
    this.credentialRelay.stop();
    this.memoryWatchdogWatcher?.stop();
    try {
      await withTimeout(
        Promise.allSettled([
          this.cleanupInitializingConnection(),
          this.initializationPromise,
        ]),
        5_000,
      );
      const cleanup = await withTimeout(
        this.session
          ? this.cleanupSession({ completeEventStream: true })
          : (this.eventStreamSender?.stop({ complete: false }) ??
              Promise.resolve()),
        5_000,
      );
      const unacknowledgedEventCount =
        this.eventStreamSender?.pendingEventCount ?? 0;
      if (cleanup.result === "timeout" && unacknowledgedEventCount > 0) {
        this.logger.error(
          "Agent server stop timed out with unacknowledged task run events",
          { unacknowledgedEventCount },
        );
      }
      // An abort during initialization leaves the root span open with no session
      // to carry it, and the caller exits the process as soon as this returns.
      await withTimeout(
        this.initializingTelemetry?.shutdown() ?? Promise.resolve(),
        5_000,
      );
    } finally {
      this.server?.close();
      this.server = null;
    }
    this.logger.debug("Agent server stopped");
  }

  /**
   * Mark the run failed after an unrecoverable crash (uncaught exception /
   * unhandled rejection). Without this a hard death is silent: the run row
   * stays non-terminal, the desktop client just sees the stream stop and shows
   * a generic "Cloud stream disconnected", and the workflow only gives up after
   * the multi-hour inactivity timeout. Best-effort and self-contained so it can
   * run from a process-level handler with no session context.
   */
  private get agentVersion(): string {
    return this.config.version ?? packageJson.version;
  }

  async reportFatalError(error: unknown): Promise<void> {
    if (error instanceof CredentialRelayError && error.code === "cancelled")
      return;
    const errorMessage = redactSecrets(
      error instanceof CredentialRelayError ||
        error instanceof CodexSubscriptionTokenError
        ? SUBSCRIPTION_TOKEN_FAILURE[this.subscriptionAdapter()].message
        : describeFatalError(error),
    );
    this.logger.error("Fatal agent-server error; marking run failed", error);

    try {
      await this.posthogAPI.updateTaskRun(
        this.config.taskId,
        this.config.runId,
        {
          ...(this.startupFailure ? {} : { status: "failed" as const }),
          error_message: `Agent server crashed: ${errorMessage}`,
          error_type: "agent_server_crash",
          state: {
            agent_version: this.agentVersion,
          },
        },
      );
    } catch (updateError) {
      this.logger.error(
        "Failed to mark run failed after fatal error",
        updateError,
      );
    }

    try {
      await this.eventStreamSender?.stop();
    } catch (stopError) {
      this.logger.error(
        "Failed to flush event stream after fatal error",
        stopError,
      );
    }

    // Mirror the crash into run telemetry and shut it down (ends the root
    // span as errored and flushes) - the process is about to die, so nothing
    // else will get this record out.
    try {
      const session = this.session;
      if (session?.telemetry) {
        session.telemetry.append(session.payload.run_id, {
          type: "notification",
          timestamp: new Date().toISOString(),
          notification: {
            jsonrpc: "2.0",
            method: POSTHOG_NOTIFICATIONS.ERROR,
            params: {
              source: "agent_server_crash",
              error: `Agent server crashed: ${errorMessage}`,
            },
          },
        });
        await session.telemetry.shutdown();
      }
    } catch (telemetryError) {
      this.logger.error(
        "Failed to flush telemetry after fatal error",
        telemetryError,
      );
    }
  }

  private subscriptionAdapter(): "claude" | "codex" {
    return this.getRuntimeAdapter() === "codex" ? "codex" : "claude";
  }

  private async refreshCodexSubscriptionTokens(): Promise<ChatgptAuthTokens> {
    try {
      return await this.codexSubscriptionTokens().refresh();
    } catch (error) {
      const code =
        error instanceof CodexSubscriptionTokenError ? error.code : "unknown";
      this.logger.warn("ChatGPT token refresh failed", { code });
      throw new Error(
        codexSubscriptionRefreshFailureMessage(
          error,
          getProjectWebUrl(this.config.apiUrl, this.config.projectId),
        ),
      );
    }
  }

  private codexSubscriptionTokens(): CodexSubscriptionTokenClient {
    if (!this.codexTokenClient) {
      if (!this.config.codexRunToken) {
        throw new CodexSubscriptionTokenError(
          "forbidden",
          0,
          "This run has no ChatGPT run token.",
        );
      }
      this.codexTokenClient = new CodexSubscriptionTokenClient({
        posthogAPI: this.posthogAPI,
        taskId: this.config.taskId,
        runId: this.config.runId,
        runToken: this.config.codexRunToken,
        logger: this.logger.child("CodexSubscriptionToken"),
      });
    }
    return this.codexTokenClient;
  }

  private reportSubscriptionTokenMissing(
    adapter: "claude" | "codex",
    reason: string,
  ): void {
    const failure = SUBSCRIPTION_TOKEN_FAILURE[adapter];
    this.initializationFailureCode = `${adapter}_credential_unavailable`;
    this.logger.warn(this.initializationFailureCode);
    try {
      this.broadcastEvent({
        type: "notification",
        timestamp: new Date().toISOString(),
        notification: {
          jsonrpc: "2.0" as const,
          method: POSTHOG_NOTIFICATIONS.INITIALIZATION_FAILED,
          params: {
            runtimeAdapter: this.getRuntimeAdapter(),
            initializationPhase: failure.phase,
            reason,
            message: failure.message,
          },
        },
      });
    } catch (error) {
      this.logger.error("Failed to report credential relay failure", error);
    }
  }

  private authenticateRequest(
    getHeader: (name: string) => string | undefined,
  ): JwtPayload {
    // Always require JWT validation - never trust unverified headers
    if (!this.config.jwtPublicKey) {
      throw new JwtValidationError(
        "Server not configured with JWT public key",
        "server_error",
      );
    }

    const authHeader = getHeader("authorization");
    if (!authHeader?.startsWith("Bearer ")) {
      throw new JwtValidationError(
        "Missing authorization header",
        "invalid_token",
      );
    }

    const token = authHeader.slice(7);
    return validateJwt(token, this.config.jwtPublicKey);
  }

  private isConfiguredRun(payload: JwtPayload): boolean {
    return (
      payload.task_id === this.config.taskId &&
      payload.run_id === this.config.runId &&
      payload.team_id === this.config.projectId
    );
  }

  private resolveCredentialResponse(params: CredentialResponseParams): {
    resolved: true;
  } {
    if (!this.credentialRelay.resolve(params)) {
      throw new Error("No pending credential request found");
    }
    return { resolved: true };
  }

  private async executeCommand(
    method: string,
    params: Record<string, unknown>,
    caller?: JwtPayload,
  ): Promise<unknown> {
    if (!this.session) {
      throw new Error("No active session");
    }

    switch (method) {
      case POSTHOG_NOTIFICATIONS.USER_MESSAGE:
      case "user_message": {
        const commandSession = this.session;
        const messageId =
          typeof params.messageId === "string" && params.messageId
            ? params.messageId
            : undefined;
        const inFlightDelivery = messageId
          ? this.inFlightMessageDeliveries.get(messageId)
          : undefined;
        if (inFlightDelivery) {
          this.logger.info("Awaiting in-flight user_message delivery", {
            messageId,
          });
          return await inFlightDelivery;
        }

        let retryCompactContinuation = false;
        if (messageId && this.deliveredMessageIds.has(messageId)) {
          if (this.pendingCompactContinuationMessageIds.has(messageId)) {
            retryCompactContinuation = true;
            this.logger.info("Retrying pending compact continuation", {
              messageId,
            });
          } else {
            this.logger.info("Duplicate user_message delivery ignored", {
              messageId,
            });
            return { stopReason: "duplicate_delivery", duplicate: true };
          }
        }

        let resolveDelivery: (result: unknown) => void = () => {};
        let rejectDelivery: (error: unknown) => void = () => {};
        const deliveryOutcome = new Promise<unknown>((resolve, reject) => {
          resolveDelivery = resolve;
          rejectDelivery = reject;
        });
        void deliveryOutcome.catch(() => {});
        if (messageId) {
          this.inFlightMessageDeliveries.set(messageId, deliveryOutcome);
        }
        let releaseNonSteerDelivery: (() => void) | undefined;
        const commitDelivery = (): void => {
          if (!messageId) return;
          this.markMessageDelivered(messageId);
        };

        try {
          if (params.steer !== true) {
            releaseNonSteerDelivery = await this.acquireNonSteerDeliveryTurn();
          }
          this.logger.debug("Received user_message command", {
            hasContent:
              typeof params.content === "string"
                ? params.content.trim().length > 0
                : Array.isArray(params.content) && params.content.length > 0,
            artifactCount: Array.isArray(params.artifacts)
              ? params.artifacts.length
              : 0,
          });
          const builtPrompt = await this.buildPromptFromContentAndArtifacts({
            content: params.content as string | ContentBlock[] | undefined,
            artifacts: Array.isArray(params.artifacts)
              ? (params.artifacts as TaskRunArtifact[])
              : [],
            taskId: commandSession.payload.task_id,
            runId: commandSession.payload.run_id,
          });
          let prompt = builtPrompt.prompt;
          if (prompt.length === 0) {
            throw new Error("User message cannot be empty");
          }

          this.logger.debug("Built user_message prompt", {
            blockTypes: prompt.map((block) => block.type),
          });
          const promptPreview = promptBlocksToText(prompt);

          this.logger.debug(
            `Processing user message (detectedPrUrl=${this.detectedPrUrl ?? "none"}): ${promptPreview.substring(0, 100)}...`,
          );

          // Apply activation-time settings before the warmed agent sees its
          // first prompt. The sandbox and session can be prepared with one
          // effort while the final composer selection uses another.
          // Resolve before buildDetectedPrContext so a warm auto-publish upgrade
          // also flips the detected-PR context to its push variant.
          const activationContext = await this.resolveActivationSettings();
          const hostContext = [
            ...activationContext,
            ...(this.detectedPrUrl
              ? [this.buildDetectedPrContext(this.detectedPrUrl)]
              : []),
          ];
          const promptMeta: Record<string, unknown> = {
            ...(builtPrompt.meta ?? {}),
            ...(messageId ? { messageId } : {}),
            budgetSteerMode: this.budgetSteerMode(),
            ...(hostContext.length > 0
              ? { prContext: hostContext.join("\n\n") }
              : {}),
          };

          if (params.steer === true) {
            let declineReason: SteerDeclineReason = "no_active_turn";
            if (this.activeStartupTurnCount > 0) {
              declineReason = "startup_turn";
            } else if (this.activeOwnedTurnCount > 0) {
              const result = await commandSession.clientConnection.prompt({
                sessionId: commandSession.acpSessionId,
                prompt,
                _meta: { ...promptMeta, steer: true },
              });
              const accepted =
                (result._meta as { steer?: unknown } | undefined)?.steer ===
                true;
              if (accepted) {
                commitDelivery();
                const outcome = { stopReason: "steered", steered: true };
                resolveDelivery(outcome);
                return outcome;
              }
              const cause = (
                result._meta as { steerDeclineCause?: unknown } | undefined
              )?.steerDeclineCause;
              declineReason =
                typeof cause === "string"
                  ? (`adapter_${cause}` as SteerDeclineReason)
                  : "adapter_rejected";
            }
            const outcome = {
              stopReason: "steer_declined",
              steered: false,
              reason: declineReason,
            };
            resolveDelivery(outcome);
            return outcome;
          }

          // Read the slash command off what the user actually typed. A deferred summary resume
          // prepends a hidden history block, and `isManualCompactPrompt` matches on the whole
          // prompt text, so checking afterwards would stop recognizing `/compact` as the first
          // message of a resumed session.
          const manualCompactPrompt = isManualCompactPrompt(prompt);

          const deferredResume = await this.preparePrewarmedResumePrompt(
            commandSession.payload,
            prompt,
          );
          prompt = deferredResume.prompt;

          commandSession.logWriter.resetTurnMessages(
            commandSession.payload.run_id,
          );

          const continueAfterCompaction = (): Promise<PromptResponse> =>
            this.runRetryWrappedTurn(() =>
              this.promptWithUpstreamRetry(
                {
                  sessionId: commandSession.acpSessionId,
                  prompt: [
                    hiddenTextBlock(buildCompactionContinuationPrompt()),
                  ],
                },
                false,
              ),
            );

          let result: PromptResponse;
          this.suppressAdapterTurnComplete =
            manualCompactPrompt || retryCompactContinuation;
          try {
            if (retryCompactContinuation) {
              result = await this.runOwnedTurn(continueAfterCompaction);
              if (messageId) {
                this.pendingCompactContinuationMessageIds.delete(messageId);
              }
            } else {
              const runPrompt = () => {
                this.emitFirstCommandDispatched();
                return this.dispatchPrompt(
                  commandSession,
                  {
                    sessionId: commandSession.acpSessionId,
                    prompt,
                    ...(Object.keys(promptMeta).length > 0
                      ? { _meta: promptMeta }
                      : {}),
                  },
                  messageId
                    ? {
                        messageId,
                        text: promptBlocksToText(builtPrompt.prompt),
                      }
                    : undefined,
                );
              };
              const runTurn = () => {
                if (this.prewarmedStartupTurnPending) {
                  this.prewarmedStartupTurnPending = false;
                  return this.runStartupTurn(runPrompt);
                }
                return this.runOwnedTurn(runPrompt);
              };
              try {
                result = await runTurn();
              } catch (error) {
                // A deferred native resume replays the whole prior transcript, which can overflow
                // the context window. Fall back the way `sendResumeContinuation` does — a fresh
                // session carrying summarized history — instead of failing the run.
                const retryPrompt =
                  deferredResume.consumed && isPromptTooLongError(error)
                    ? await this.retryOversizedDeferredResume(
                        commandSession.payload,
                        builtPrompt.prompt,
                      )
                    : null;
                if (!retryPrompt) {
                  throw error;
                }
                prompt = retryPrompt;
                result = await runTurn();
              }

              if (
                result.stopReason === "end_turn" &&
                manualCompactPrompt &&
                !compactionFailed(result)
              ) {
                commitDelivery();
                if (messageId) {
                  this.pendingCompactContinuationMessageIds.add(messageId);
                }
                // `/compact` is an SDK-local command, so without a follow-up the
                // cloud run reports completion before the model resumes the task.
                this.recordTurnUsage(result.usage);
                result = await this.runOwnedTurn(continueAfterCompaction);
                if (messageId) {
                  this.pendingCompactContinuationMessageIds.delete(messageId);
                }
              }
            }
          } catch (error) {
            await commandSession.logWriter.flushAll();
            const failureDisposition = await this.handleTurnFailure(
              commandSession.payload,
              "followup",
              error,
            );
            if (failureDisposition !== "recoverable") {
              throw error;
            }
            commitDelivery();
            if (deferredResume.consumed) {
              this.resumeState = null;
              this.nativeResume = null;
            }
            const outcome = { stopReason: "error_recoverable" };
            resolveDelivery(outcome);
            return outcome;
          } finally {
            this.suppressAdapterTurnComplete = false;
          }
          commitDelivery();
          if (deferredResume.consumed) {
            this.resumeState = null;
            this.nativeResume = null;
          }

          this.logger.debug("User message completed", {
            stopReason: result.stopReason,
          });

          if (result.stopReason === "end_turn") {
            void this.syncCloudBranchMetadata(commandSession.payload);
          }

          this.recordTurnUsage(result.usage);
          const turnTraceId = this.turnTraceId(result);
          this.broadcastTurnComplete(result.stopReason, turnTraceId);

          if (result.stopReason === "end_turn") {
            // Relay the response to Slack. For follow-ups this is the primary
            // delivery path — the HTTP caller only handles reactions. Echo the
            // initiating message's id so the backend can attribute the answer,
            // and the turn's trace id so a rating on the reply names the turn.
            this.relayAgentResponse(
              commandSession.payload,
              messageId,
              turnTraceId,
            ).catch((err) =>
              this.logger.debug("Failed to relay follow-up response", err),
            );
          }

          // Flush logs and include the assistant's response text so callers
          // (e.g. Slack follow-up forwarding) can extract it without racing
          // against async log persistence to object storage.
          let assistantMessage: string | undefined;
          try {
            await commandSession.logWriter.flush(
              commandSession.payload.run_id,
              {
                coalesce: true,
              },
            );
            assistantMessage = commandSession.logWriter.getFullAgentResponse(
              commandSession.payload.run_id,
            );
          } catch {
            this.logger.debug("Failed to extract assistant message from logs");
          }

          const outcome = {
            stopReason: result.stopReason,
            ...(assistantMessage && { assistant_message: assistantMessage }),
            // The caller posts this answer itself when the relay above found no
            // message to send, so it needs the turn's trace id on the same terms.
            ...(turnTraceId && { trace_id: turnTraceId }),
          };
          resolveDelivery(outcome);
          return outcome;
        } catch (error) {
          rejectDelivery(error);
          throw error;
        } finally {
          releaseNonSteerDelivery?.();
          if (
            messageId &&
            this.inFlightMessageDeliveries.get(messageId) === deliveryOutcome
          ) {
            this.inFlightMessageDeliveries.delete(messageId);
          }
        }
      }

      case POSTHOG_NOTIFICATIONS.CANCEL:
      case "cancel": {
        this.session.cancellationVersion += 1;
        this.logger.debug("Cancel requested", {
          acpSessionId: this.session.acpSessionId,
        });
        if (this.isRetryWrappedSession(this.session)) {
          this.cancelledStartupSessions.add(this.session);
        }
        this.upstreamRetryControllers.get(this.session)?.abort();
        await this.session.clientConnection.cancel({
          sessionId: this.session.acpSessionId,
        });
        return { cancelled: true };
      }

      case POSTHOG_NOTIFICATIONS.CLOSE:
      case "close": {
        this.logger.debug("Close requested");
        await this.cleanupSession();
        return { closed: true };
      }

      case "posthog/set_config_option":
      case "set_config_option": {
        const configId = params.configId as string;
        const value = params.value as string;

        this.logger.debug("Set config option requested", { configId, value });

        const result =
          await this.session.clientConnection.setSessionConfigOption({
            sessionId: this.session.acpSessionId,
            configId,
            value,
          });

        return {
          configOptions: result.configOptions,
        };
      }

      case POSTHOG_METHODS.REFRESH_SESSION:
      case "posthog/refresh_session":
      case "refresh_session":
        return await this.queueSessionRefresh(this.session, params);

      case POSTHOG_METHODS.SIDE_QUESTION:
      case "side_question": {
        const question = params.question as string;

        this.logger.debug("Side question requested");

        // Returned as the command result rather than emitted as a session
        // update: a side question is ephemeral, so it must not reach the
        // event stream or the persisted transcript.
        return await this.session.clientConnection.extMethod(
          POSTHOG_METHODS.SIDE_QUESTION,
          { sessionId: this.session.acpSessionId, question },
        );
      }

      case POSTHOG_NOTIFICATIONS.PERMISSION_RESPONSE:
      case "permission_response": {
        const requestId = params.requestId as string;
        const optionId = params.optionId as string;
        const customInput = params.customInput as string | undefined;
        const answers = params.answers as Record<string, string> | undefined;
        const confirmPersistentApproval =
          params.confirmPersistentApproval === true;

        this.logger.debug("Permission response received", {
          requestId,
          optionId,
        });

        const resolved = this.resolvePermission(
          requestId,
          optionId,
          customInput,
          answers,
          { answeredByUserId: caller?.user_id, confirmPersistentApproval },
        );
        if (resolved === "not_found") {
          throw new Error(
            `No pending permission request found for id: ${requestId}`,
          );
        }
        if (resolved === "invalid_option") {
          throw new Error(
            `Option "${optionId}" was not offered for permission request ${requestId}`,
          );
        }
        return { resolved: true };
      }

      case POSTHOG_NOTIFICATIONS.MCP_RESPONSE:
      case "mcp_response": {
        const resolved = this.mcpRelayServer?.resolveResponse(
          params as unknown as McpRelayResponse,
        );
        // Logged so the desktop's response behavior is visible from the
        // readable sandbox side, not just the (often invisible) desktop logs.
        this.logger.debug("MCP relay response received", {
          requestId: String(params.requestId),
          server: String(params.server),
          resolved,
        });
        if (!resolved) {
          throw new Error(
            `No pending MCP relay request found for id: ${String(params.requestId)}`,
          );
        }
        return { resolved: true };
      }

      default:
        throw new Error(`Unknown method: ${method}`);
    }
  }

  private async measureInitialization<T>(
    phase: Parameters<AgentBootTracker["measure"]>[0],
    work: () => Promise<T>,
  ): Promise<T> {
    this.shutdownController.signal.throwIfAborted();
    const result = await this.bootTracker.measure(phase, work);
    this.shutdownController.signal.throwIfAborted();
    return result;
  }

  private createContextSelection(
    runId: string,
    history: string,
    injected: string[] = [],
  ): ContextSelection {
    return new ContextSelection(
      this.contextSelectionAPI,
      runId,
      (event) =>
        this.emitConsoleLog(
          "debug",
          "context_selection",
          "context_selection",
          event,
        ),
      this.config.version ?? packageJson.version,
      history,
      injected,
    );
  }

  private async initializeSession(
    payload: JwtPayload,
    sseController: SseController | null,
  ): Promise<void> {
    this.shutdownController.signal.throwIfAborted();
    if (sseController) {
      this.initializingSseController = sseController;
      const events = this.pendingEvents;
      this.pendingEvents = [];
      for (const event of events) this.sendSseEvent(sseController, event);
    }
    // Race condition guard: autoInitializeSession() starts first, but while it awaits
    // newSession() (which takes ~1-2s for MCP metadata fetch), the Temporal relay connects
    // to GET /events. That handler sees this.session === null and calls initializeSession()
    // again, creating a duplicate session that sends the same prompt twice — resulting in
    // duplicate Slack messages. This lock ensures the second caller waits for the first
    // initialization to finish and reuses the session.
    if (this.initializationPromise) {
      this.logger.debug("Waiting for in-progress initialization", {
        runId: payload.run_id,
      });
      await this.initializationPromise;
      // After waiting, just attach the SSE controller if needed
      if (this.session && sseController) {
        this.session.sseController = sseController;
        this.session.hasDesktopConnected = true;
        this.replayPendingEvents();
      }
      return;
    }

    this.bootTracker = new AgentBootTracker(
      payload.run_id,
      this.httpReadyBootMs,
      this.config.launcherToProcessMs,
    );
    this.startupFailure = undefined;
    this.initializationFailureCode = undefined;
    this.initializationPromise = this._doInitializeSession(payload);
    const initStartedAt = Date.now();
    try {
      await this.initializationPromise;
    } catch (error) {
      if (this.shutdownController.signal.aborted) throw error;
      if (this.bootTracker.snapshot().state === "ready") throw error;
      this.logger.error(
        "Agent session initialization failed",
        redactSecrets(describeFatalError(error)),
      );
      this.startupFailure = readStartupFailure(error) ?? {
        provider: this.getRuntimeAdapter(),
        phase: "session_setup",
        reason: null,
        retryability: "unknown",
      };
      if (
        error instanceof CredentialRelayError ||
        error instanceof CodexSubscriptionTokenError
      ) {
        const transient =
          error instanceof CodexSubscriptionTokenError &&
          (error.code === "request_failed" ||
            error.code === "openai_unavailable");
        this.startupFailure = {
          provider: this.subscriptionAdapter(),
          phase: "session_setup",
          reason: transient
            ? "credential_service_unavailable"
            : "credential_unavailable",
          retryability: transient ? "transient" : "requires_action",
        };
        this.initializationFailureCode = `${this.subscriptionAdapter()}_credential_unavailable`;
      }
      this.bootTracker.markFailed();
      const telemetry = this.initializingTelemetry;
      telemetry?.append(payload.run_id, {
        type: "notification",
        timestamp: new Date().toISOString(),
        notification: {
          jsonrpc: "2.0",
          method: POSTHOG_NOTIFICATIONS.INITIALIZATION_FAILED,
          params: {
            runtimeAdapter: this.getRuntimeAdapter(),
            startupFailure: this.startupFailure,
            initializationPhase: "session_setup",
            initMs: Date.now() - initStartedAt,
            requestedModel: this.config.model,
            gatewayConfigured: Boolean(
              process.env.AI_GATEWAY_URL && process.env.AI_GATEWAY_TOKEN,
            ),
            errorType:
              error instanceof Error && error.name === "TimeoutError"
                ? "timeout"
                : "error",
          },
        },
      });
      throw error;
    } finally {
      await this.initializingTelemetry?.shutdown();
      await this.cleanupInitializingConnection();
      this.initializingConnection = null;
      this.initializingTelemetry = undefined;
      this.initializationPromise = null;
      this.initializingSseController = null;
    }
  }

  /**
   * The transport retries a rejected token but not a 5xx or a socket error, so one blip
   * would silently degrade the session. Retry, then give up so a task or run that
   * genuinely does not exist still starts the session.
   */
  private async fetchForSessionContext<T>(
    fetch: () => Promise<T>,
    onGiveUp: (error: unknown) => void,
  ): Promise<T | null> {
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        return await fetch();
      } catch (err) {
        if (attempt === 2) {
          onGiveUp(err);
          return null;
        }
        await sleepWithBackoff(attempt, {
          initialDelayMs: 250,
          maxDelayMs: 1000,
        });
      }
    }
    return null;
  }

  /**
   * The task's origin decides which origin-gated local tools load, so a transient failure here
   * would silently drop report_activity from an analysis run.
   */
  private async fetchTaskForSessionContext(
    taskId: string,
  ): Promise<Task | null> {
    return this.fetchForSessionContext(
      () => this.posthogAPI.getTask(taskId),
      (error) =>
        this.logger.warn("Failed to fetch task for session context", {
          taskId,
          error,
        }),
    );
  }

  /**
   * The run carries the session's system prompt, which newSession fixes once, so a later
   * refresh cannot repair a run lost to a blip here. Without the run the stage is also
   * unknown, so routing falls back to the env product.
   */
  private async fetchTaskRunForSessionContext(
    taskId: string,
    runId: string,
  ): Promise<TaskRun | null> {
    return this.fetchForSessionContext(
      () => this.posthogAPI.getTaskRun(taskId, runId),
      (error) =>
        this.logger.warn("Failed to fetch task run for session context", {
          taskId,
          runId,
          error,
        }),
    );
  }

  private async _doInitializeSession(payload: JwtPayload): Promise<void> {
    if (this.session) {
      await this.cleanupSession();
    }

    this.resumeState = null;
    this.nativeResume = null;
    this.preSessionEvents = [];
    this.prewarmedRun = false;
    this.storeSkillsActivationResolved = false;
    this.prewarmedStartupTurnPending = false;
    this.autoPublishStateResolved = false;
    this.warmReasoningEffortResolved = false;

    this.logger.debug("Initializing session", {
      runId: payload.run_id,
      taskId: payload.task_id,
    });

    const deviceInfo: DeviceInfo = {
      type: "cloud",
      name: process.env.HOSTNAME || "cloud-sandbox",
    };

    const mcpToolPoliciesPromise = this.loadMcpToolPolicies(
      this.config.mcpServers ?? [],
    );
    const [preTaskRun, preTask] = await this.measureInitialization(
      "context_fetch",
      () =>
        Promise.all([
          this.fetchTaskRunForSessionContext(payload.task_id, payload.run_id),
          this.fetchTaskForSessionContext(payload.task_id),
        ]),
    );
    const launchSources = {
      payload,
      task: preTask,
      taskRun: preTaskRun,
      config: this.config,
      env: process.env,
    };
    const launch = readRunLaunch(launchSources);
    this.taskRepositories = launch.repositories;
    if (launch.policySource !== "server") {
      this.logger.warn("run_policy_not_from_server", {
        runId: payload.run_id,
        source: launch.policySource,
      });
    }

    this.runUsage = new RunUsageAccumulator();
    this.runUsageRunId = payload.run_id;
    this.lastBudgetSnapshot = undefined;
    this.lastPersistedBudgetKey = undefined;
    this.budgetPersistInFlightKey = undefined;
    seedRunUsage(this.runUsage, launch.tokenUsage);
    this.prewarmedRun = launch.prewarmed === true;
    this.prewarmedStartupTurnPending = this.prewarmedRun;

    const runtimeAdapter = this.getRuntimeAdapter();
    assertRuntimeEnforcesRunPolicy(launch.policy, runtimeAdapter);

    const telemetry = this.createRunTelemetry(
      payload,
      deviceInfo,
      runtimeAdapter,
    );
    this.initializingTelemetry = telemetry;

    const ownSubscription =
      (runtimeAdapter === "codex"
        ? this.config.codexModelAccess
        : this.config.claudeModelAccess) === "own-subscription";
    let gatewayEnv: GatewayEnv | null = null;
    if (ownSubscription) {
      this.exportServerEnvironment();
    } else {
      gatewayEnv = this.configureEnvironment({
        runSpanContext: telemetry?.getRunSpanContext(),
        isInternal: launch.internal,
        originProduct: launch.originProduct,
        gatewayProduct: launch.policy.billingProduct,
        signalReportId: launch.signalReportId,
        aiStage: launch.aiStage,
        aiAgentName: launch.aiAgentName,
        taskId: payload.task_id,
        taskRunId: payload.run_id,
        taskUserId: launch.userId,
        taskTitle: launch.title,
        taskOriginKey: launch.originKey,
        repositories: launch.repositories,
        runtimeAdapter,
        sandboxEnvironmentId: launch.sandboxEnvironmentId,
        snapshotKind: launch.snapshotKind,
        prewarmed: launch.prewarmed,
        executionEnvironment: "cloud",
        sharedPromptCache: launch.sharedPromptCache,
        runPolicySource: launch.policySource,
      });
    }

    // Only that stamped header makes the run id a trace the generations land
    // in. Unconditional so a re-init on this instance drops a stale run's id.
    this.stampedRunTraceId =
      gatewayEnv?.openaiCustomHeaders?.["X-PostHog-Trace-Id"] ?? null;

    if (this.config.repoReadyFile && gatewayEnv?.anthropicBaseUrl) {
      // Authed so this cache-warm matches the session's own authed fetch
      // (the models cache is keyed on auth presence).
      void fetchGatewayModels({
        gatewayUrl: gatewayEnv.anthropicBaseUrl,
        authToken: gatewayEnv.anthropicAuthToken,
        projectId: Number(gatewayEnv.posthogProjectId) || undefined,
      }).catch(() => {});
    }

    // Unconditional so a re-init on the same instance drops the previous run's product
    // behavior and PR URL.
    await this.openProductSession(readProductLaunch(launchSources));
    const prUrl = this.detectedPrUrl;

    // Before the prompt: its skills-store section counts the stubs on disk.
    await this.installStoreSkills(
      payload.task_id,
      payload.run_id,
      launch.runState,
    );
    // Before the adapter starts: Claude and Codex read these files when the session opens.
    this.agentInstructions = await new AgentInstructionFiles(this.logger).sync(
      launch.runState,
      { taskId: payload.task_id, runId: payload.run_id },
    );

    if (
      launch.policy.expectsSystemPrompt &&
      !systemPromptAppendText(launch.systemPrompt)
    ) {
      this.logger.warn("posthog_ai_run_state_system_prompt_missing", {
        runId: payload.run_id,
        parsed: launch.systemPromptValid,
      });
    }

    const sessionSystemPrompt = this.buildSessionSystemPrompt(
      prUrl,
      launch.systemPrompt,
    );
    const codexInstructions =
      runtimeAdapter === "codex"
        ? this.buildCodexInstructions(sessionSystemPrompt)
        : undefined;

    const posthogAPI = new PostHogAPIClient({
      apiUrl: this.config.apiUrl,
      projectId: this.config.projectId,
      getApiKey: () => this.config.apiKey,
      userAgent: `posthog/cloud.hog.dev; version: ${this.config.version ?? packageJson.version}`,
    });

    const logWriter = new SessionLogWriter({
      posthogAPI,
      logger: this.createLogger("[SessionLogWriter]"),
      sinks: telemetry ? [telemetry] : undefined,
    });

    let claudeSubscriptionToken: string | null = null;
    if (
      this.config.claudeModelAccess === "own-subscription" &&
      runtimeAdapter === "claude"
    ) {
      try {
        claudeSubscriptionToken = await this.credentialRelay.request(
          "claude_subscription_token",
        );
      } catch (error) {
        if (this.shutdownController.signal.aborted) throw error;
        const reason = error instanceof Error ? error.message : String(error);
        this.logger.warn("Claude subscription token relay failed", { reason });
        this.reportSubscriptionTokenMissing("claude", reason);
        throw error;
      }
    }

    let codexSubscriptionTokens: ChatgptAuthTokens | null = null;
    if (
      this.config.codexModelAccess === "own-subscription" &&
      runtimeAdapter === "codex"
    ) {
      try {
        codexSubscriptionTokens = await this.codexSubscriptionTokens().get();
      } catch (error) {
        if (this.shutdownController.signal.aborted) throw error;
        const reason =
          error instanceof CodexSubscriptionTokenError
            ? error.code
            : error instanceof Error
              ? error.message
              : String(error);
        this.logger.warn("ChatGPT token request failed", { reason });
        this.reportSubscriptionTokenMissing("codex", reason);
        throw error;
      }
    }

    this.shutdownController.signal.throwIfAborted();
    const acpConnection = createAcpConnection({
      adapter: runtimeAdapter,
      taskRunId: payload.run_id,
      taskId: payload.task_id,
      deviceType: deviceInfo.type,
      logWriter,
      eventIdSource: this.nextEventId,
      onWireMessage: (message, eventId) =>
        this.handleAcpTransportMessage(message, eventId),
      stampedRunTraceId: this.stampedRunTraceId,
      logger: this.logger,
      claudeAgentLogger: this.createLogger("[ClaudeAcpAgent]"),
      processCallbacks: isTaskRunSandbox(process.env)
        ? {
            onProcessSpawned: ({ pid }) => {
              void this.cliProcesses.spawned(pid);
            },
            onProcessExited: (pid) => {
              void this.cliProcesses.exited(pid);
            },
          }
        : undefined,
      claudeGatewayEnv:
        runtimeAdapter !== "codex" && claudeSubscriptionToken === null
          ? (gatewayEnv ?? undefined)
          : undefined,
      claudeMachineAuth:
        runtimeAdapter !== "codex" && claudeSubscriptionToken !== null
          ? { oauthToken: claudeSubscriptionToken }
          : undefined,
      claudeListModels:
        runtimeAdapter !== "codex" && claudeSubscriptionToken !== null
          ? () => posthogAPI.getTaskModels()
          : undefined,
      codexOptions:
        runtimeAdapter === "codex"
          ? {
              cwd: codexProcessCwd(this.config),
              // Routing a plan run through the gateway would bill us as well.
              ...(codexSubscriptionTokens || !gatewayEnv
                ? {}
                : codexAuthFromGatewayEnv(gatewayEnv)),
              // Bundled-binary hint for the native codex CLI: the codex
              // binary itself, or any file in its directory. Set in the
              // sandbox image (POSTHOG_CODEX_BINARY_PATH); when unset the
              // adapter uses the @openai/codex vendored binary.
              binaryPath: process.env.POSTHOG_CODEX_BINARY_PATH,
              model: this.config.model ?? DEFAULT_CODEX_MODEL,
              // Claude-only levels like ultracode must not leak into codex.
              reasoningEffort:
                this.config.reasoningEffort &&
                isSupportedReasoningEffort(
                  "codex",
                  this.config.model ?? DEFAULT_CODEX_MODEL,
                  this.config.reasoningEffort,
                )
                  ? this.config.reasoningEffort
                  : undefined,
              serviceTier: this.config.serviceTier,
              configOverrides: codexConfigOverrides(launch),
              toolOnly: launch.policy.toolOnly,
              developerInstructions: codexInstructions,
              httpHeaders: codexSubscriptionTokens
                ? undefined
                : gatewayEnv?.openaiCustomHeaders,
              chatgptAuthTokens: codexSubscriptionTokens ?? undefined,
              refreshChatgptAuthTokens: codexSubscriptionTokens
                ? () => this.refreshCodexSubscriptionTokens()
                : undefined,
            }
          : undefined,
      onStructuredOutput: async (output) => {
        await this.posthogAPI.setTaskRunOutput(
          payload.task_id,
          payload.run_id,
          {
            output,
          },
        );
      },
    });

    this.initializingConnection = acpConnection;
    this.adapterEmittedTurnComplete = false;
    const clientStream = ndJsonStream(
      acpConnection.clientStreams.writable as WritableStream<Uint8Array>,
      acpConnection.clientStreams.readable as ReadableStream<Uint8Array>,
    );

    const clientConnection = new ClientSideConnection(
      () => this.createCloudClient(payload),
      clientStream,
    );

    const initializeResult = await this.measureInitialization(
      "acp_initialize",
      () =>
        clientConnection.initialize({
          protocolVersion: PROTOCOL_VERSION,
          clientCapabilities: {},
        }),
    );
    const steering = extractSteeringCapability(initializeResult);
    const conversationClear =
      extractConversationClearCapability(initializeResult);

    // Preserve native Codex modes for cloud runs so they behave the same as
    // local sessions. Claude keeps the historical auto-approved default when
    // PostHog Desktop has not explicitly selected a mode.
    const initialPermissionMode: PermissionMode =
      launch.initialPermissionMode ??
      (runtimeAdapter === "codex" ? "auto" : "bypassPermissions");
    const sessionCwd = this.config.repositoryPath ?? "/tmp/workspace";
    // Only a run with no repository at all gets the discover-and-clone tools;
    // a multi-repository workspace already has its repos on disk.
    const channelMode =
      !this.config.repositoryPath && this.taskRepositories.length === 0;
    const sessionMeta = {
      sessionId: payload.run_id,
      taskRunId: payload.run_id,
      taskId: payload.task_id,
      environment: "cloud",
      mode: this.getEffectiveMode(payload),
      systemPrompt: sessionSystemPrompt,
      ...(this.config.model && { model: this.config.model }),
      allowedDomains: this.config.allowedDomains,
      jsonSchema: launch.jsonSchema,
      permissionMode: initialPermissionMode,
      ...(channelMode && { channelMode: true }),
      budgetSteer: { mode: this.budgetSteerMode() },
      posthogExecPermissionRegex: this.posthogExecPermissionRegexSource,
      ...(launch.policy.finishTool && { finishTool: true }),
      ...(launch.policy.finishReportRequired && {
        finishReportRequired: true,
      }),
      ...(launch.policy.reportActivityTool && { reportActivityTool: true }),
      ...(launch.disableRepoHooks && { disableRepoHooks: true }),
      ...(this.config.baseBranch && { baseBranch: this.config.baseBranch }),
      ...(runtimeAdapter === "claude" &&
        this.config.contextWindow && {
          contextWindow: this.config.contextWindow,
        }),
      ...(runtimeAdapter === "claude" &&
        this.config.fastMode !== undefined && {
          fastMode: this.config.fastMode,
        }),
      ...this.buildClaudeCodeSessionMeta(runtimeAdapter, launch.disableSkills),
    };

    await this.measureInitialization("repository_ready", () =>
      this.waitForRepoReady(),
    );
    const existingPrCheckoutPromise =
      this.buildExistingPrCheckoutPromise(prUrl);
    // Overlap the best-effort PR checkout with the rest of session setup. The
    // checkout promise is always awaited in `finally` so a throw from
    // installSkillBundleArtifacts / prepareNativeResume / startMcpRelayServer
    // can never abandon an in-flight `gh pr checkout` that would keep mutating
    // the working tree after session start has been abandoned — the awaited
    // settle (plus the checkout's own abort-on-return) cancels it. The overlap
    // is safe despite both touching repositoryPath: skill bundles install under
    // `.posthog/skills/<runId>/...`, which is gitignored (untracked) in target
    // repos, so `git checkout` — which only updates tracked files — cannot
    // conflict with those writes or leave them associated with the wrong branch.
    const [nativeResume, sessionMcpServers, mcpToolApprovals] =
      await this.measureInitialization("session_dependencies", async () => {
        try {
          await this.installSkillBundleArtifacts(
            payload.task_id,
            payload.run_id,
            this.getArtifactsById(
              preTaskRun?.artifacts,
              launch.pendingUserArtifactIds,
            ),
          );
          const preparedNativeResume = await this.prepareNativeResume(
            payload,
            posthogAPI,
            preTaskRun,
            runtimeAdapter,
            sessionCwd,
            initialPermissionMode,
          );
          const preparedMcpServers: AcpMcpServer[] = toAcpMcpServers([
            ...(this.config.mcpServers ?? []),
            ...(await this.startMcpRelayServer()),
          ]);
          return [
            preparedNativeResume,
            preparedMcpServers,
            this.applyMcpToolPolicies(await mcpToolPoliciesPromise),
          ] as const;
        } finally {
          if (existingPrCheckoutPromise) {
            this.logExistingPrCheckoutResult(
              prUrl,
              await existingPrCheckoutPromise,
            );
          }
        }
      });

    let effectiveSessionMeta: typeof sessionMeta & {
      mcpToolApprovals: McpToolApprovals;
      nativeGoal?: NonNullable<ResumeState["nativeGoal"]>;
    } = { ...sessionMeta, mcpToolApprovals };

    const acpSessionId = await this.measureInitialization(
      "session_create",
      async () => {
        let sessionId: string | null = null;
        if (nativeResume) {
          try {
            await clientConnection.resumeSession({
              sessionId: nativeResume.sessionId,
              cwd: sessionCwd,
              mcpServers: sessionMcpServers,
              _meta: {
                ...effectiveSessionMeta,
                sessionId: nativeResume.sessionId,
              },
            });
            sessionId = nativeResume.sessionId;
            this.nativeResume = nativeResume;
            this.logger.debug("ACP session resumed", {
              acpSessionId: sessionId,
              runId: payload.run_id,
              warm: nativeResume.warm,
            });
          } catch (error) {
            // resumeState is still loaded, so the summary resume path takes over
            // on the fresh session below.
            this.logger.warn("Native resume failed; starting a fresh session", {
              sessionId: nativeResume.sessionId,
              error: error instanceof Error ? error.message : String(error),
            });
          }
        }
        if (!sessionId) {
          this.shutdownController.signal.throwIfAborted();
          const restoredNativeGoal =
            this.getNativeGoalForFreshSession(runtimeAdapter);
          if (restoredNativeGoal) {
            effectiveSessionMeta = {
              ...effectiveSessionMeta,
              nativeGoal: restoredNativeGoal,
            };
          }
          const sessionResponse = await clientConnection.newSession({
            cwd: sessionCwd,
            mcpServers: sessionMcpServers,
            _meta: effectiveSessionMeta,
          });
          sessionId = sessionResponse.sessionId;
          this.logger.debug("ACP session created", {
            acpSessionId: sessionId,
            runId: payload.run_id,
          });
        }
        return sessionId;
      },
    );
    this.evaluatedPrUrls.clear();
    this.prAttributionChain = Promise.resolve();

    // Assigning this.session admits /command requests. Restore context and choose the startup
    // action first so a forwarded message cannot be overtaken by a second startup decision.
    const initialTaskMessage = await this.prepareInitialTaskMessage(
      payload,
      preTaskRun,
    );

    this.shutdownController.signal.throwIfAborted();
    this.initializingConnection = null;
    const resumeState = this.resumeState as ResumeState | null;
    this.session = {
      contextSelection: this.createContextSelection(
        payload.run_id,
        resumeState
          ? formatConversationForResume(resumeState.conversation)
          : "",
        resumeState?.injectedReferences ?? [],
      ),
      cancellationVersion: 0,
      payload,
      acpSessionId,
      acpConnection,
      clientConnection,
      sseController: this.initializingSseController,
      deviceInfo,
      logWriter,
      telemetry,
      permissionMode: initialPermissionMode,
      hasDesktopConnected: this.initializingSseController !== null,
      sessionMeta: effectiveSessionMeta,
    };
    this.initializingTelemetry = undefined;
    this.flushPreSessionEvents();
    this.flushPendingProcessKills();

    this.logger = new Logger({
      debug: true,
      prefix: "[AgentServer]",
      onLog: (level, scope, message, data) => {
        this.emitConsoleLog(level, scope, message, data);
      },
    });

    this.sessionReadyBootMs = Math.round(process.uptime() * 1000);
    this.sessionInitMs = Math.max(
      0,
      Date.now() - (this.barrierReleasedAtMs ?? Date.now()),
    );
    this.bootTracker.markReady();
    this.logger.debug("Session initialized successfully", {
      bootMs: this.sessionReadyBootMs,
      sessionInitMs: this.sessionInitMs,
    });
    this.logger.debug(
      `Agent version: ${this.config.version ?? packageJson.version}`,
    );
    // The version probe spawns a process, so it runs beside the startup turn. Its records reach
    // the run log through the session logger installed above.
    void logAgentshRuntimeInfo(this.logger).catch((error) =>
      this.logger.debug("Failed to read agentsh runtime info", error),
    );
    this.logger.debug(`Initial permission mode: ${initialPermissionMode}`);

    // Lifecycle handshake: clients gate "agent is ready to accept user
    // messages" on this notification. Persisted to the session log so
    // warm reconnects (sandbox restart with snapshot resume) replay it
    // and see the agent come online again.
    const runStartedNotification = {
      jsonrpc: "2.0" as const,
      method: POSTHOG_NOTIFICATIONS.RUN_STARTED,
      params: {
        sessionId: acpSessionId,
        runId: payload.run_id,
        taskId: payload.task_id,
        agentVersion: this.config.version ?? packageJson.version,
        ...(steering ? { steering } : {}),
        // Absent on older agents, which is exactly what the host gates on.
        ...(conversationClear ? { conversationClear } : {}),
      },
    };
    this.broadcastAndPersistNotification(runStartedNotification);

    // Mirror the "agent" setup step onto the ingest leg the client is reading;
    // the orchestrator's completed progress only lands in Django.
    const agentStartedProgress = {
      jsonrpc: "2.0" as const,
      method: POSTHOG_NOTIFICATIONS.PROGRESS,
      params: {
        group: `setup:${payload.run_id}`,
        step: "agent",
        status: "completed",
        label: "Started agent",
      },
    };
    this.broadcastAndPersistNotification(agentStartedProgress);

    // Signal in_progress so the UI can start polling for updates
    this.startupFailure = undefined;
    await this.posthogAPI
      .updateTaskRun(
        payload.task_id,
        payload.run_id,
        {
          status: "in_progress",
          error_message: null,
          state: {
            agent_version: this.agentVersion,
            ...(isBenjaminEnabled() && {
              benjamin_version: BENJAMIN_UPSTREAM_COMMIT,
            }),
          },
        },
        AbortSignal.timeout(2_000),
      )
      .catch((err) =>
        this.logger.debug("Failed to set task run to in_progress", err),
      );

    await this.runStartupTurn(() =>
      this.sendInitialTaskMessage(payload, initialTaskMessage),
    );
  }

  private extractErrorClassification(error: unknown): {
    classification: AgentErrorClassification;
    message: string;
    cause: string;
    retryAfterMs?: number;
    madeProgress: boolean;
    usage?: NonNullable<PromptResponse["usage"]>;
  } {
    const message =
      error instanceof Error ? error.message : String(error ?? "");

    // Prefer the structured `data` carried on RequestError if present.
    const parsed = errorWithClassificationSchema.safeParse(error);
    if (parsed.success) {
      // The adapter puts a safe diagnostic cause on `data.result` because the
      // ACP message contains text for the live client.
      const cause = sanitizeAgentErrorCause(
        parsed.data.data.result || message,
        parsed.data.data.classification,
      );
      return {
        classification: parsed.data.data.classification,
        message,
        cause,
        retryAfterMs:
          parsed.data.data.retryAfterMs ??
          agentErrorRetryAfterMs(parsed.data.data.result || message),
        madeProgress: parsed.data.data.madeProgress ?? false,
        usage: parsed.data.data.usage,
      };
    }

    const classification = classifyAgentError(message);
    return {
      classification,
      message,
      cause: sanitizeAgentErrorCause(message, classification),
      retryAfterMs: agentErrorRetryAfterMs(message),
      madeProgress: false,
    };
  }

  private async runOwnedTurn<T>(operation: () => Promise<T>): Promise<T> {
    this.activeOwnedTurnCount += 1;
    try {
      return await operation();
    } finally {
      this.activeOwnedTurnCount -= 1;
    }
  }

  private async runStartupTurn<T>(operation: () => Promise<T>): Promise<T> {
    this.activeStartupTurnCount += 1;
    try {
      return await this.runRetryWrappedTurn(() => this.runOwnedTurn(operation));
    } finally {
      this.activeStartupTurnCount -= 1;
    }
  }

  private isRetryWrappedSession(session: ActiveSession): boolean {
    return (this.retryWrappedSessionDepth.get(session) ?? 0) > 0;
  }

  private async runRetryWrappedTurn<T>(
    operation: () => Promise<T>,
  ): Promise<T> {
    const session = this.session;
    if (session) {
      this.retryWrappedSessionDepth.set(
        session,
        (this.retryWrappedSessionDepth.get(session) ?? 0) + 1,
      );
    }
    try {
      return await operation();
    } finally {
      if (session) {
        const depth = this.retryWrappedSessionDepth.get(session) ?? 0;
        if (depth <= 1) {
          this.retryWrappedSessionDepth.delete(session);
          this.cancelledStartupSessions.delete(session);
        } else {
          this.retryWrappedSessionDepth.set(session, depth - 1);
        }
      }
    }
  }

  private async acquireNonSteerDeliveryTurn(): Promise<() => void> {
    const previous = this.nonSteerDeliveryTail;
    let release!: () => void;
    this.nonSteerDeliveryTail = new Promise<void>((resolve) => {
      release = resolve;
    });
    await previous;
    return release;
  }

  private async dispatchPrompt(
    session: ActiveSession,
    request: PromptRequest,
    humanMessage?: HumanMessage,
  ): Promise<PromptResponse> {
    const cancellationVersion = session.cancellationVersion;
    const context = humanMessage
      ? await session.contextSelection.prepare(humanMessage)
      : "";
    if (
      this.session !== session ||
      session.cancellationVersion !== cancellationVersion
    ) {
      return { stopReason: "cancelled" };
    }
    session.contextSelection.recordInjected(context);
    const result = await session.clientConnection.prompt({
      ...request,
      prompt: context
        ? [...request.prompt, hiddenTextBlock(context)]
        : request.prompt,
    });
    if (result.stopReason !== "cancelled" && this.session === session) {
      session.contextSelection.recordTurn(
        humanMessage,
        session.logWriter.getFullAgentResponse(session.payload.run_id) ?? "",
      );
    }
    return result;
  }

  private reportUpstreamTurnRetry(
    session: ActiveSession,
    classification: AgentErrorClassification,
    attempt: number,
    delayMs: number,
    retrySignal: AbortSignal,
  ): void {
    const signal = AbortSignal.any([retrySignal, AbortSignal.timeout(30_000)]);
    // Serialize state writes so a slow request cannot overwrite a later attempt.
    const report = (this.upstreamRetryReports.get(session) ?? Promise.resolve())
      .then(async () => {
        if (signal.aborted || this.session !== session) return;
        await this.posthogAPI.updateTaskRun(
          session.payload.task_id,
          session.payload.run_id,
          {
            state: {
              upstream_turn_retry: {
                classification,
                attempt,
                delay_ms: delayMs,
              },
            },
          },
          signal,
        );
      })
      .catch((error: unknown) => {
        this.logger.debug("Failed to persist the upstream turn retry", {
          error,
        });
      });
    this.upstreamRetryReports.set(session, report);
  }

  /**
   * Send an initial/resume turn prompt, absorbing transient upstream
   * failures with a bounded number of retries. These turns run unattended
   * (no user watching who could retry), so without this a single transient
   * transport cut fails the whole run. A stream that died mid-response has
   * already delivered the original prompt into the session history, so that
   * case retries with a hidden continuation; failures where the request may
   * never have been processed re-send the original prompt instead.
   */
  private async promptWithUpstreamRetry(
    request: PromptRequest,
    recordFailedUsage = true,
    humanMessage?: HumanMessage,
  ): Promise<PromptResponse> {
    const originatingSession = this.session;
    if (
      !originatingSession ||
      originatingSession.acpSessionId !== request.sessionId
    ) {
      throw new Error("Agent session changed before the turn could be sent");
    }
    let retries = 0;
    let continueInterruptedTurn = false;
    let retryUsage: NonNullable<PromptResponse["usage"]> | undefined;
    if (this.cancelledStartupSessions.delete(originatingSession)) {
      return { stopReason: "cancelled" };
    }
    let retryController = this.upstreamRetryControllers.get(originatingSession);
    if (!retryController || retryController.signal.aborted) {
      retryController = new AbortController();
      this.upstreamRetryControllers.set(originatingSession, retryController);
    }
    const retrySignal = AbortSignal.any([
      retryController.signal,
      this.shutdownController.signal,
    ]);
    for (;;) {
      const session = this.session;
      if (session !== originatingSession) {
        throw new Error(
          "Agent session changed before the turn could be retried",
        );
      }
      this.emitFirstCommandDispatched();
      const attempt = continueInterruptedTurn
        ? {
            sessionId: session.acpSessionId,
            prompt: [
              hiddenTextBlock(
                "The previous response was interrupted by a transient connection error. " +
                  "Continue from where you left off — do not repeat work that already completed.",
              ),
            ],
          }
        : {
            ...request,
            sessionId: session.acpSessionId,
            prompt:
              retries > 0
                ? request.prompt.map(hiddenPromptBlock)
                : request.prompt,
          };
      try {
        const response = await this.dispatchPrompt(
          session,
          attempt,
          humanMessage,
        );
        if (this.session !== originatingSession) {
          throw new Error(
            "Agent session changed before the turn result was handled",
          );
        }
        const usage = mergeUsage(retryUsage, response.usage ?? undefined);
        return { ...response, ...(usage ? { usage } : {}) };
      } catch (error) {
        const {
          classification,
          message,
          cause,
          retryAfterMs,
          madeProgress,
          usage,
        } = this.extractErrorClassification(error);
        const accumulatedUsage = mergeUsage(retryUsage, usage);
        if (
          this.session === originatingSession &&
          (this.cancelledStartupSessions.delete(originatingSession) ||
            retrySignal.aborted)
        ) {
          return {
            stopReason: "cancelled",
            ...(accumulatedUsage ? { usage: accumulatedUsage } : {}),
          };
        }
        const retryable =
          isRetryableUpstreamErrorClassification(classification);
        const delayMs = upstreamTurnRetryDelayMs(
          classification,
          retries,
          retryAfterMs,
        );
        if (delayMs === undefined) {
          if (recordFailedUsage && this.session === originatingSession) {
            await this.recordTurnUsage(
              accumulatedUsage,
              originatingSession.payload,
            );
          }
          if (retryable && accumulatedUsage) {
            throw new RequestError(-32603, message, {
              classification,
              result: cause,
              madeProgress: continueInterruptedTurn || madeProgress,
              usage: accumulatedUsage,
            });
          }
          throw error;
        }
        retryUsage = accumulatedUsage;
        retries += 1;
        // Only a mid-response stream death guarantees the prompt reached the
        // model; connection/timeout/status failures re-send the original.
        continueInterruptedTurn ||=
          classification === "upstream_stream_terminated" || madeProgress;
        this.logger.warn(
          "Turn hit a transient upstream failure; retrying after a delay",
          {
            classification,
            message,
            attempt: retries,
            delayMs,
            continueInterruptedTurn,
          },
        );
        this.reportUpstreamTurnRetry(
          originatingSession,
          classification,
          retries,
          delayMs,
          retrySignal,
        );
        await sleepWithBackoff(0, { initialDelayMs: delayMs }, retrySignal);
        if (this.session !== originatingSession) {
          throw new Error(
            "Agent session changed before the turn could be retried",
          );
        }
        if (
          this.cancelledStartupSessions.delete(originatingSession) ||
          retrySignal.aborted
        ) {
          return {
            stopReason: "cancelled",
            ...(retryUsage ? { usage: retryUsage } : {}),
          };
        }
      }
    }
  }

  private async handleTurnFailure(
    payload: JwtPayload,
    phase: "initial" | "resume" | "followup",
    error: unknown,
  ): Promise<TurnFailureDisposition> {
    const { classification, message, cause, usage } =
      this.extractErrorClassification(error);
    const isUpstreamFailure =
      isRetryableUpstreamErrorClassification(classification);
    const isTurnWithoutResponse =
      classification === "turn_ended_without_response";
    const displayMessage = isUpstreamFailure
      ? UPSTREAM_PROVIDER_FAILURE_MESSAGE
      : message || "Agent error";
    const isInteractiveFollowup =
      phase === "followup" && this.getEffectiveMode(payload) === "interactive";
    const retryableFollowup = isTurnWithoutResponse && isInteractiveFollowup;
    const retryableDelivery =
      classification === "content_block_rejection" && phase === "followup";
    const recoverable = isUpstreamFailure && isInteractiveFollowup;
    const expectedIdleTransportClosure =
      recoverable && /^ACP connection closed$/i.test(message.trim());
    const suppressClientError =
      retryableFollowup || expectedIdleTransportClosure;
    const activeSessionOwnsFailure =
      this.session?.payload.run_id === payload.run_id;

    this.logger.error(`send_${phase}_task_message_failed`, {
      classification,
      message,
      recoverable,
      retryableDelivery,
    });

    if (phase === "followup" && activeSessionOwnsFailure) {
      await this.recordTurnUsage(usage, payload);
    }
    const failureSessionStillActive =
      this.session?.payload.run_id === payload.run_id;

    if (retryableDelivery) {
      return "retryable_delivery";
    }

    if (!suppressClientError && failureSessionStillActive) {
      this.broadcastTurnFailure(classification, displayMessage);
    }

    if (recoverable) {
      if (failureSessionStillActive) {
        this.broadcastTurnComplete("error_recoverable");
      }
      return "recoverable";
    }

    if (retryableFollowup) {
      return "retryable_followup";
    }

    // Keep the live-client message separate from a bounded diagnostic cause.
    // Upstream failures need the same actionable retry guidance in persisted
    // task state and Slack notifications.
    const persistedMessage = isUpstreamFailure
      ? displayMessage
      : cause || displayMessage;
    await this.signalTaskComplete(payload, "error", persistedMessage, {
      errorCategory: classification,
    });
    return "terminal";
  }

  private broadcastTurnFailure(
    classification: AgentErrorClassification,
    message: string,
  ): void {
    if (!this.session) return;
    this.broadcastAndPersistNotification({
      jsonrpc: "2.0",
      method: "session/update",
      params: {
        sessionId: this.session.acpSessionId,
        update: {
          sessionUpdate: "error",
          errorType: classification,
          message,
        },
      },
    });
  }

  private async prepareInitialTaskMessage(
    payload: JwtPayload,
    prefetchedRun?: TaskRun | null,
  ): Promise<PreparedInitialTaskMessage> {
    let taskRun = prefetchedRun ?? null;
    try {
      const refresh = await withTimeout(
        this.posthogAPI.getTaskRun(payload.task_id, payload.run_id),
        INITIAL_TASK_RUN_REFRESH_TIMEOUT_MS,
      );
      if (refresh.result === "success") taskRun = refresh.value;
    } catch (error) {
      this.logger.debug("Failed to refresh task run before initial message", {
        taskId: payload.task_id,
        runId: payload.run_id,
        error,
      });
    }

    if (!taskRun) {
      throw new Error(
        "Could not load task run to determine its initial prompt",
      );
    }
    const acknowledgementPath = this.pendingPromptAcknowledgementPath(taskRun);
    if (acknowledgementPath) {
      try {
        await access(acknowledgementPath);
        await this.clearPendingInitialPromptState(payload, taskRun);
        return { taskRun, action: "idle" };
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      }
    }
    const taskRunState = taskRun.state;
    const prewarmed = taskRunState.prewarmed === true;
    const sameRunResume =
      taskRunState.same_run_resume === true ||
      taskRunState.handoff_resumed === true ||
      this.getResumeRunId(taskRun) === payload.run_id;
    const hasPendingUserPrompt =
      (typeof taskRunState?.pending_user_message === "string" &&
        taskRunState.pending_user_message.trim().length > 0) ||
      (Array.isArray(taskRunState?.pending_user_artifact_ids) &&
        taskRunState.pending_user_artifact_ids.length > 0);

    // Load the summary fallback before deciding to idle. A prewarmed run that idles here reads
    // this state when its first message arrives, and initialization may have failed to fetch the
    // run that `prepareNativeResume` needed — leaving both resume fields empty and starting the
    // resumed task with none of its prior conversation.
    if (!this.nativeResume && !this.resumeState) {
      const resumeRunId = this.getResumeRunId(taskRun);
      if (resumeRunId) {
        await this.loadResumeState(
          payload.task_id,
          resumeRunId,
          payload.run_id,
        );
      }
    }

    this.prewarmedRun = prewarmed;
    // Activation clears await_user_message when Temporal accepts the signal, before the agent
    // receives it. Only an explicit same-run restart transfers startup ownership back to the agent.
    const awaitsForwardedMessage =
      prewarmed && !sameRunResume && !hasPendingUserPrompt;
    // The forwarded message owns the startup turn only while the run waits for it. When startup
    // sends the pending prompt itself, the next message is a normal follow-up, so a steer during
    // that turn must reach the agent instead of being declined.
    this.prewarmedStartupTurnPending = awaitsForwardedMessage;
    if (awaitsForwardedMessage) {
      return { taskRun, action: "wait" };
    }

    if (!hasPendingUserPrompt && process.env.POSTHOG_RESUME_IDLE === "1") {
      return { taskRun, action: "idle" };
    }
    return {
      taskRun,
      action:
        this.nativeResume || this.resumeState?.conversation.length
          ? "resume"
          : "initial",
    };
  }

  private async sendInitialTaskMessage(
    payload: JwtPayload,
    prepared: PreparedInitialTaskMessage,
  ): Promise<void> {
    if (prepared.action === "wait" || prepared.action === "idle") {
      return this.sendInitialTaskMessageInOrder(payload, prepared);
    }
    const release = await this.acquireNonSteerDeliveryTurn();
    try {
      await this.sendInitialTaskMessageInOrder(payload, prepared);
    } finally {
      release();
    }
  }

  private async sendInitialTaskMessageInOrder(
    payload: JwtPayload,
    { taskRun, action }: PreparedInitialTaskMessage,
  ): Promise<void> {
    if (!this.session) return;
    if (action === "wait") {
      this.logger.debug("Prewarmed run awaits its forwarded first message");
      return;
    }
    if (action === "idle") {
      await this.settleIdleResume(payload);
      return;
    }
    if (action === "resume") {
      if (this.nativeResume) {
        await this.sendResumeContinuation(payload, taskRun);
      } else {
        await this.sendResumeMessage(payload, taskRun);
      }
      return;
    }

    const prewarmed = taskRun.state.prewarmed === true;
    let promptDispatched = false;
    let releaseSelfDelivery: (() => void) | undefined;
    try {
      const task = await this.posthogAPI.getTask(payload.task_id);

      const initialPromptOverride = taskRun
        ? this.getInitialPromptOverride(taskRun)
        : null;
      const pendingUserPrompt = await this.getPendingUserPrompt(taskRun);
      // A prewarmed run gets its first message forwarded as a user_message
      // signal on activation; building one from task.description here too
      // would deliver it twice (and without the forwarded artifacts).
      let initialPrompt: ContentBlock[] = [];
      let initialPromptMeta: Record<string, unknown> | undefined;
      let initialPromptMessageId: string | undefined;
      if (pendingUserPrompt?.prompt.length) {
        initialPrompt = pendingUserPrompt.prompt;
        initialPromptMeta = pendingUserPrompt.meta;
        initialPromptMessageId = pendingUserPrompt.messageId;
      } else if (initialPromptOverride) {
        initialPrompt = [{ type: "text", text: initialPromptOverride }];
      } else if (task.description && !prewarmed) {
        initialPrompt = [{ type: "text", text: task.description }];
      }

      if (initialPrompt.length === 0) {
        this.logger.debug(
          prewarmed
            ? "Prewarmed run awaits its forwarded first message, skipping initial message"
            : "Task has no description, skipping initial message",
        );
        return;
      }

      this.logger.debug("Sending initial task message", {
        taskId: payload.task_id,
        descriptionLength: promptBlocksToText(initialPrompt).length,
        usedInitialPromptOverride: !!initialPromptOverride,
        usedPendingUserMessage: !!pendingUserPrompt?.prompt.length,
      });

      this.session.logWriter.resetTurnMessages(payload.run_id);
      const acpSessionId = this.session.acpSessionId;
      if (!acpSessionId) {
        throw new Error("Agent session is missing its ACP session ID");
      }

      if (initialPromptMessageId) {
        if (
          this.deliveredMessageIds.has(initialPromptMessageId) ||
          this.inFlightMessageDeliveries.has(initialPromptMessageId)
        ) {
          this.logger.info(
            "Pending message already delivered by a forwarded command; skipping the startup prompt",
            { messageId: initialPromptMessageId },
          );
          return;
        }
        releaseSelfDelivery = this.beginSelfDelivery(initialPromptMessageId);
      }
      promptDispatched = true;

      const result = await this.promptWithUpstreamRetry(
        {
          sessionId: acpSessionId,
          prompt: initialPrompt,
          ...(initialPromptMeta ? { _meta: initialPromptMeta } : {}),
        },
        true,
        {
          messageId: initialPromptMessageId ?? `initial:${payload.run_id}`,
          text: promptBlocksToText(initialPrompt),
        },
      );

      this.logger.debug("Initial task message completed", {
        stopReason: result.stopReason,
      });

      await this.clearPendingInitialPromptState(payload, taskRun);

      if (result.stopReason === "end_turn") {
        void this.syncCloudBranchMetadata(payload);
      }

      this.recordTurnUsage(result.usage);
      const turnTraceId = this.turnTraceId(result);
      this.broadcastTurnComplete(result.stopReason, turnTraceId);

      if (result.stopReason === "end_turn") {
        await this.relayAgentResponse(payload, undefined, turnTraceId);
      }

      await this.finalizeRunTelemetry(payload);
    } catch (error) {
      this.logger.error("Failed to send initial task message", error);
      if (this.session) {
        await this.session.logWriter.flushAll();
      }
      if (promptDispatched) {
        await this.clearPendingInitialPromptState(payload, taskRun);
      }
      await this.handleTurnFailure(payload, "initial", error);
    } finally {
      releaseSelfDelivery?.();
    }
  }

  private async sendResumeMessage(
    payload: JwtPayload,
    taskRun: TaskRun | null,
    reservedMessageId?: string,
  ): Promise<boolean> {
    if (!this.session || !this.resumeState) return false;
    const resumeState = this.resumeState;
    return await this.runStartupTurn(() =>
      this.runResumeTurn(
        payload,
        taskRun,
        "Resume message",
        async () => {
          const conversationSummary = formatConversationForResume(
            resumeState.conversation,
          );

          const pendingUserPrompt = await this.getPendingUserPrompt(taskRun);

          let resumePromptBlocks: ContentBlock[];
          let resumePromptMeta: Record<string, unknown> | undefined;
          let resumePromptMessageId: string | undefined;
          if (pendingUserPrompt?.prompt.length) {
            resumePromptMeta = pendingUserPrompt.meta;
            resumePromptMessageId = pendingUserPrompt.messageId;
            resumePromptBlocks = [
              hiddenTextBlock(
                "You are resuming a previous conversation. Use the current workspace contents together with the preserved conversation history below.\n\n" +
                  `Here is the conversation history from the previous session:\n\n` +
                  `${conversationSummary}\n\n` +
                  `The user has sent a new message:\n\n`,
              ),
              ...pendingUserPrompt.prompt,
              hiddenTextBlock(
                "\n\nRespond to the user's new message above. You have full context from the previous session.",
              ),
            ];
          } else {
            resumePromptBlocks = [
              hiddenTextBlock(
                "You are resuming a previous conversation. Use the current workspace contents together with the preserved conversation history below.\n\n" +
                  `Here is the conversation history from the previous session:\n\n` +
                  `${conversationSummary}\n\n` +
                  `Continue from where you left off. The user is waiting for your response.`,
              ),
            ];
          }

          this.logger.debug("Sending resume message", {
            taskId: payload.task_id,
            conversationTurns: resumeState.conversation.length,
            promptLength: promptBlocksToText(resumePromptBlocks).length,
            hasPendingUserMessage: !!pendingUserPrompt?.prompt.length,
          });

          return {
            prompt: resumePromptBlocks,
            ...(resumePromptMeta ? { meta: resumePromptMeta } : {}),
            messageId: resumePromptMessageId,
            humanMessage: pendingUserPrompt?.humanMessage,
          };
        },
        reservedMessageId ? { reservedMessageId } : {},
      ),
    );
  }

  private async settleIdleResume(payload: JwtPayload): Promise<void> {
    if (!this.session) return;

    this.logger.debug("Idle resume settled without a turn", {
      taskId: payload.task_id,
      runId: payload.run_id,
      sessionId: this.nativeResume?.sessionId,
      warm: this.nativeResume?.warm,
    });

    this.broadcastTurnComplete(IDLE_RESUME_STOP_REASON);
    await this.session.logWriter.flushAll();
  }

  private async preparePrewarmedResumePrompt(
    payload: JwtPayload,
    prompt: ContentBlock[],
  ): Promise<{ prompt: ContentBlock[]; consumed: boolean }> {
    if (!this.prewarmedRun && process.env.POSTHOG_RESUME_IDLE !== "1") {
      return { prompt, consumed: false };
    }

    if (this.nativeResume) {
      this.logger.debug("Applying deferred native resume to user message", {
        taskId: payload.task_id,
        sessionId: this.nativeResume.sessionId,
        warm: this.nativeResume.warm,
      });
      return { prompt, consumed: true };
    }

    if (!this.resumeState?.conversation.length) {
      return { prompt, consumed: false };
    }

    const resumeState = this.resumeState;

    this.logger.debug("Applying deferred summary resume to user message", {
      taskId: payload.task_id,
      conversationTurns: resumeState.conversation.length,
    });

    return {
      prompt: this.wrapPromptWithSummaryResume(resumeState, prompt),
      consumed: true,
    };
  }

  /** Wrap the user's message in the previous session's conversation, hidden from the transcript. */
  private wrapPromptWithSummaryResume(
    resumeState: ResumeState,
    prompt: ContentBlock[],
  ): ContentBlock[] {
    const conversationSummary = formatConversationForResume(
      resumeState.conversation,
    );
    return [
      hiddenTextBlock(
        "You are resuming a previous conversation. Use the current workspace contents together with the preserved conversation history below.\n\n" +
          `Here is the conversation history from the previous session:\n\n` +
          `${conversationSummary}\n\n` +
          "The user has sent a new message:\n\n",
      ),
      ...prompt,
      hiddenTextBlock(
        "\n\nRespond to the user's new message above. You have full context from the previous session.",
      ),
    ];
  }

  /**
   * Recover a deferred native resume whose transcript overflowed the context window: open a fresh
   * session and rebuild the prompt around summarized history instead. Returns the replacement
   * prompt, or null when there is nothing to fall back to.
   *
   * `sendResumeContinuation` gets this through `runResumeTurn`'s `retryOnOversizedPrompt`, but a
   * prewarmed run defers its resume onto the first forwarded `user_message` and never goes through
   * that path — without this it would fail the run instead of retrying.
   */
  private async retryOversizedDeferredResume(
    payload: JwtPayload,
    prompt: ContentBlock[],
  ): Promise<ContentBlock[] | null> {
    if (this.oversizedResumeRetried || !this.session) {
      return null;
    }
    this.oversizedResumeRetried = true;

    const taskRun = await this.refreshTaskRunForResume(payload, null);
    const resumeRunId = this.getResumeRunId(taskRun);
    if (!resumeRunId) return null;
    if (!this.resumeState) {
      try {
        await this.loadResumeState(
          payload.task_id,
          resumeRunId,
          payload.run_id,
        );
      } catch (error) {
        this.logger.warn("Failed to reload resume state for retry", {
          error: getErrorMessage(error),
        });
        return null;
      }
    }
    const resumeState = this.resumeState;
    if (!resumeState?.conversation.length) return null;

    try {
      const response = await this.session.clientConnection.newSession({
        cwd: this.config.repositoryPath ?? "/tmp/workspace",
        mcpServers: this.config.mcpServers ?? [],
        _meta: this.session.sessionMeta,
      });
      this.session.acpSessionId = response.sessionId;
    } catch (error) {
      this.logger.warn("Failed to start fresh session for oversized resume", {
        error: getErrorMessage(error),
      });
      return null;
    }

    this.logger.warn(
      "Deferred resume prompt exceeded the context window; retrying on a fresh session with summarized history",
      { taskId: payload.task_id, runId: payload.run_id },
    );
    return this.wrapPromptWithSummaryResume(resumeState, prompt);
  }

  private async sendResumeContinuation(
    payload: JwtPayload,
    taskRun: TaskRun | null,
  ): Promise<void> {
    if (!this.session) return;
    await this.runStartupTurn(() =>
      this.runResumeTurn(
        payload,
        taskRun,
        "Resume continuation",
        async () => {
          const pendingUserPrompt = await this.getPendingUserPrompt(taskRun);
          const prompt: ContentBlock[] = pendingUserPrompt?.prompt.length
            ? pendingUserPrompt.prompt
            : [
                hiddenTextBlock(
                  "Continue from where you left off. The user is waiting for your response.",
                ),
              ];
          this.logger.debug("Sending resume continuation", {
            taskId: payload.task_id,
            sessionId: this.nativeResume?.sessionId,
            warm: this.nativeResume?.warm,
            hasPendingUserMessage: !!pendingUserPrompt?.prompt.length,
          });

          return {
            prompt,
            ...(pendingUserPrompt?.meta
              ? { meta: pendingUserPrompt.meta }
              : {}),
            messageId: pendingUserPrompt?.messageId,
            humanMessage: pendingUserPrompt?.humanMessage,
          };
        },
        { retryOnOversizedPrompt: true },
      ),
    );
  }

  private async refreshTaskRunForResume(
    payload: JwtPayload,
    fallback: TaskRun | null,
  ): Promise<TaskRun | null> {
    try {
      return await this.posthogAPI.getTaskRun(payload.task_id, payload.run_id);
    } catch (error) {
      this.logger.debug("Failed to refresh task run before resume", {
        taskId: payload.task_id,
        runId: payload.run_id,
        error,
      });
      return fallback;
    }
  }

  /**
   * A native resume replays the prior transcript verbatim; when that
   * transcript no longer fits the context window, every request (including
   * auto-compaction) is rejected, so the only way forward is a fresh session
   * seeded with the summarized history the non-native resume path uses.
   */
  private async retryOversizedResumeOnFreshSession(
    payload: JwtPayload,
    taskRun: TaskRun | null,
    reservedMessageId?: string,
  ): Promise<boolean> {
    if (this.oversizedResumeRetried || !this.session) {
      return false;
    }
    this.oversizedResumeRetried = true;

    const resumeRunId = this.getResumeRunId(taskRun);
    if (!resumeRunId) return false;
    if (!this.resumeState) {
      try {
        await this.loadResumeState(
          payload.task_id,
          resumeRunId,
          payload.run_id,
        );
      } catch (error) {
        this.logger.warn("Failed to reload resume state for retry", {
          error: getErrorMessage(error),
        });
        return false;
      }
    }
    if (!this.resumeState?.conversation.length) return false;

    this.logger.warn(
      "Resume prompt exceeded the context window; retrying on a fresh session with summarized history",
      { taskId: payload.task_id, runId: payload.run_id },
    );

    try {
      const response = await this.session.clientConnection.newSession({
        cwd: this.config.repositoryPath ?? "/tmp/workspace",
        mcpServers: toAcpMcpServers(this.config.mcpServers ?? []),
        _meta: this.session.sessionMeta,
      });
      this.session.acpSessionId = response.sessionId;
    } catch (error) {
      this.logger.warn("Failed to start fresh session for oversized resume", {
        error: getErrorMessage(error),
      });
      return false;
    }

    try {
      return await this.sendResumeMessage(payload, taskRun, reservedMessageId);
    } finally {
      this.resumeState = null;
      this.nativeResume = null;
    }
  }

  private async runResumeTurn(
    payload: JwtPayload,
    taskRun: TaskRun | null,
    logLabel: string,
    buildPrompt: () => Promise<BuiltPrompt>,
    opts: {
      retryOnOversizedPrompt?: boolean;
      reservedMessageId?: string;
    } = {},
  ): Promise<boolean> {
    if (!this.session) return false;

    let promptDispatched = false;
    let heldMessageId = opts.reservedMessageId;
    let releaseSelfDelivery: (() => void) | undefined;
    try {
      const builtPrompt = await buildPrompt();

      const acpSessionId = this.session.acpSessionId;
      if (!acpSessionId) {
        throw new Error("Agent session is missing its ACP session ID");
      }

      // The fresh-session retry rebuilds the same pending message. It reuses the reservation
      // that the failed attempt still holds, because a second reservation reads as a duplicate
      // delivery and sends nothing.
      if (
        builtPrompt.messageId &&
        builtPrompt.messageId !== opts.reservedMessageId
      ) {
        if (
          this.deliveredMessageIds.has(builtPrompt.messageId) ||
          this.inFlightMessageDeliveries.has(builtPrompt.messageId)
        ) {
          return false;
        }
        releaseSelfDelivery = this.beginSelfDelivery(builtPrompt.messageId);
        heldMessageId = builtPrompt.messageId;
      }
      this.session.logWriter.resetTurnMessages(payload.run_id);
      promptDispatched = true;

      const result = await this.promptWithUpstreamRetry(
        {
          sessionId: acpSessionId,
          prompt: builtPrompt.prompt,
          ...(builtPrompt.meta ? { _meta: builtPrompt.meta } : {}),
        },
        true,
        builtPrompt.humanMessage,
      );

      this.logger.debug(`${logLabel} completed`, {
        stopReason: result.stopReason,
      });

      // Kept until the turn succeeds so a prompt-too-long retry can reuse it.
      this.resumeState = null;
      this.nativeResume = null;

      await this.clearPendingInitialPromptState(payload, taskRun);

      if (result.stopReason === "end_turn") {
        void this.syncCloudBranchMetadata(payload);
      }

      this.recordTurnUsage(result.usage);
      const turnTraceId = this.turnTraceId(result);
      this.broadcastTurnComplete(result.stopReason, turnTraceId);

      if (result.stopReason === "end_turn") {
        await this.relayAgentResponse(payload, undefined, turnTraceId);
      }

      await this.finalizeRunTelemetry(payload);
    } catch (error) {
      this.logger.error(`Failed to send ${logLabel.toLowerCase()}`, error);
      if (this.session) {
        await this.session.logWriter.flushAll();
      }
      // The retry owns the outcome only when it sends a prompt. If it sends nothing, this turn
      // must still report the failure, so the run does not stay in progress with no answer.
      if (
        opts.retryOnOversizedPrompt &&
        isPromptTooLongError(error) &&
        (await this.retryOversizedResumeOnFreshSession(
          payload,
          taskRun,
          heldMessageId,
        ))
      ) {
        return true;
      }
      if (promptDispatched) {
        await this.clearPendingInitialPromptState(payload, taskRun);
      }
      await this.handleTurnFailure(payload, "resume", error);
    } finally {
      releaseSelfDelivery?.();
    }
    return promptDispatched;
  }

  private getInitialPromptOverride(taskRun: TaskRun): string | null {
    const override = taskRun.state.initial_prompt_override;
    return typeof override === "string" ? override.trim() || null : null;
  }

  private markMessageDelivered(messageId: string): void {
    this.deliveredMessageIds.add(messageId);
    if (this.deliveredMessageIds.size > 500) {
      const oldest = this.deliveredMessageIds.values().next().value;
      if (oldest !== undefined) {
        this.deliveredMessageIds.delete(oldest);
        this.pendingCompactContinuationMessageIds.delete(oldest);
      }
    }
  }

  private async getPendingUserPrompt(
    taskRun: TaskRun | null,
  ): Promise<BuiltPrompt | null> {
    if (!taskRun) return null;
    const state = taskRun.state;
    const message = state.pending_user_message;
    const pendingMessageId =
      typeof state.pending_user_message_id === "string" &&
      state.pending_user_message_id
        ? state.pending_user_message_id
        : undefined;
    const artifactIds = Array.isArray(state.pending_user_artifact_ids)
      ? state.pending_user_artifact_ids.filter(
          (artifactId): artifactId is string =>
            typeof artifactId === "string" && artifactId.trim().length > 0,
        )
      : [];

    // The run's artifact manifest can momentarily lag the pending-artifact ids
    // when a run starts right after the attachments were uploaded. If we were
    // asked for artifacts the manifest doesn't list yet, poll the run with a
    // short backoff so a transient gap doesn't drop the attachment and send the
    // agent the bare "Attached files: …" description instead of the file it was
    // promised.
    let manifest = taskRun.artifacts ?? [];
    let resolvedArtifacts = this.getArtifactsById(manifest, artifactIds, {
      warnOnMissing: false,
    });
    if (
      artifactIds.length > 0 &&
      resolvedArtifacts.length < artifactIds.length
    ) {
      manifest =
        (await this.resolvePendingArtifactManifest(
          taskRun,
          artifactIds,
          manifest,
        )) ?? manifest;
      resolvedArtifacts = this.getArtifactsById(manifest, artifactIds);
    }

    const prompt = await this.buildPromptFromContentAndArtifacts({
      content: typeof message === "string" ? message : undefined,
      artifacts: resolvedArtifacts,
      taskId: taskRun.task,
      runId: taskRun.id,
    });

    // Skill bundles are installed silently, so only non-skill attachments are
    // expected to surface as content (hydrated into resource_link blocks). Ids
    // the manifest still can't account for are treated as attachments, not
    // skills — better to over-warn than to silently mislead. `message` here is
    // plain text, so every resource_link block is a hydrated attachment.
    const expectedAttachmentCount = artifactIds.filter((artifactId) => {
      const known = manifest.find((artifact) => artifact.id === artifactId);
      return known ? known.type !== "skill_bundle" : true;
    }).length;
    const hydratedAttachmentCount = prompt.prompt.filter(
      (block) => block.type === "resource_link",
    ).length;
    const lostAttachmentCount =
      expectedAttachmentCount - hydratedAttachmentCount;

    if (lostAttachmentCount > 0) {
      this.logger.warn("Pending user attachments could not be loaded", {
        taskId: taskRun.task,
        runId: taskRun.id,
        requestedArtifactCount: artifactIds.length,
        expectedAttachmentCount,
        hydratedAttachmentCount,
        lostAttachmentCount,
      });
      prompt.prompt.push({
        type: "text",
        text: buildMissingAttachmentNotice(lostAttachmentCount),
      });
    }

    this.logger.debug("Built pending user prompt", {
      hasMessage: typeof message === "string" && message.trim().length > 0,
      requestedArtifactCount: artifactIds.length,
      hydratedAttachmentCount,
      lostAttachmentCount,
      blockTypes: prompt.prompt.map((block) => block.type),
    });
    if (prompt.prompt.length === 0) {
      return null;
    }
    return {
      ...prompt,
      messageId: pendingMessageId,
      humanMessage: {
        messageId: pendingMessageId ?? `pending:${taskRun.id}`,
        text: promptBlocksToText(prompt.prompt),
      },
    };
  }

  private async resolvePendingArtifactManifest(
    taskRun: TaskRun,
    artifactIds: string[],
    initialManifest: TaskRunArtifact[],
  ): Promise<TaskRunArtifact[] | null> {
    let latestManifest = initialManifest;

    for (let attempt = 1; attempt <= PENDING_ARTIFACT_MAX_ATTEMPTS; attempt++) {
      const refreshed = await this.refetchRunArtifacts(taskRun);
      if (refreshed) {
        const mergedManifest = [...latestManifest];
        for (const artifact of refreshed) {
          const existingIndex = mergedManifest.findIndex(
            (existing) =>
              (artifact.id && existing.id === artifact.id) ||
              (artifact.storage_path &&
                existing.storage_path === artifact.storage_path),
          );
          if (existingIndex >= 0) {
            mergedManifest[existingIndex] = artifact;
          } else {
            mergedManifest.push(artifact);
          }
        }
        latestManifest = mergedManifest;
        const resolvedArtifacts = this.getArtifactsById(
          latestManifest,
          artifactIds,
          { warnOnMissing: false },
        );
        if (resolvedArtifacts.length === artifactIds.length) {
          return latestManifest;
        }
      }

      if (attempt < PENDING_ARTIFACT_MAX_ATTEMPTS) {
        await sleep(PENDING_ARTIFACT_RETRY_DELAY_MS * attempt);
      }
    }

    return latestManifest.length > 0 ? latestManifest : null;
  }

  // Best-effort refetch of a run's artifact manifest. Returns null on any error
  // so the caller can fall back to the manifest it already has.
  private async refetchRunArtifacts(
    taskRun: TaskRun,
  ): Promise<TaskRunArtifact[] | null> {
    try {
      const refreshed = await this.posthogAPI.getTaskRun(
        taskRun.task,
        taskRun.id,
      );
      return refreshed.artifacts ?? null;
    } catch (error) {
      this.logger.debug("Failed to refetch run artifacts for pending prompt", {
        taskId: taskRun.task,
        runId: taskRun.id,
        error,
      });
      return null;
    }
  }

  private getClearedPendingUserState(taskRun: TaskRun | null): string[] | null {
    const state = taskRun?.state;
    if (!state) {
      return null;
    }

    const pendingKeys = [
      "pending_user_message",
      "pending_user_artifact_ids",
      "pending_user_message_id",
      "pending_user_message_ts",
    ].filter((key) => key in state);

    return pendingKeys.length > 0 ? pendingKeys : null;
  }

  private pendingPromptAcknowledgementPath(
    taskRun: TaskRun | null,
  ): string | null {
    if (
      !this.config.agentStateDir ||
      !taskRun ||
      !this.getClearedPendingUserState(taskRun)
    )
      return null;
    const state = taskRun.state;
    const key = createHash("sha256")
      .update(
        JSON.stringify([
          taskRun.id,
          state.pending_user_message_id,
          state.pending_user_message_ts,
          state.pending_user_message,
          state.pending_user_artifact_ids,
        ]),
      )
      .digest("hex");
    return join(this.config.agentStateDir, "prompt-acknowledgements", key);
  }

  private async clearPendingInitialPromptState(
    payload: JwtPayload,
    taskRun: TaskRun | null,
  ): Promise<void> {
    const stateRemoveKeys = this.getClearedPendingUserState(taskRun);
    if (!stateRemoveKeys) {
      return;
    }

    const acknowledgementPath = this.pendingPromptAcknowledgementPath(taskRun);
    if (acknowledgementPath) {
      await mkdir(dirname(acknowledgementPath), { recursive: true });
      await writeFile(acknowledgementPath, "");
    }

    try {
      await this.posthogAPI.updateTaskRun(payload.task_id, payload.run_id, {
        state_remove_keys: stateRemoveKeys,
      });
    } catch (error) {
      this.logger.warn("Failed to clear pending prompt state", {
        taskId: payload.task_id,
        runId: payload.run_id,
        error: getErrorMessage(error),
      });
    }
  }

  private beginSelfDelivery(messageId: string): () => void {
    this.markMessageDelivered(messageId);
    let release: () => void = () => {};
    const outcome = new Promise<unknown>((resolve) => {
      release = () => {
        this.inFlightMessageDeliveries.delete(messageId);
        resolve({ stopReason: "duplicate_delivery", duplicate: true });
      };
    });
    void outcome.catch(() => {});
    this.inFlightMessageDeliveries.set(messageId, outcome);
    return release;
  }

  private async buildPromptFromContentAndArtifacts({
    content,
    artifacts,
    taskId,
    runId,
  }: {
    content?: string | ContentBlock[];
    artifacts?: TaskRunArtifact[];
    taskId: string;
    runId: string;
  }): Promise<BuiltPrompt> {
    const contentBlocks = content ? normalizeCloudPromptContent(content) : [];
    await this.installSkillBundleArtifacts(taskId, runId, artifacts ?? []);
    const localSkillContext = this.buildInstalledSkillPromptContext(
      contentBlocks,
      runId,
      artifacts ?? [],
    );
    const artifactBlocks = await this.hydrateArtifactsToPrompt(
      taskId,
      runId,
      (artifacts ?? []).filter((artifact) => artifact.type !== "skill_bundle"),
    );

    return {
      prompt: [...contentBlocks, ...artifactBlocks],
      ...(localSkillContext
        ? {
            meta: {
              localSkillContext: localSkillContext.context,
              ...(localSkillContext.skillName
                ? { localSkillName: localSkillContext.skillName }
                : {}),
            } satisfies Record<string, unknown>,
          }
        : {}),
    };
  }

  private getArtifactsById(
    artifacts: TaskRunArtifact[] | undefined,
    artifactIds: string[],
    // The speculative pre-refetch resolve passes false: a miss there is expected
    // (it's what triggers the refetch), so warning would be premature and would
    // double up with the post-refetch warning for a genuinely missing artifact.
    { warnOnMissing = true }: { warnOnMissing?: boolean } = {},
  ): TaskRunArtifact[] {
    if (!artifacts?.length || artifactIds.length === 0) {
      return [];
    }

    const artifactsById = new Map(
      artifacts
        .filter(
          (artifact): artifact is TaskRunArtifact & { id: string } =>
            typeof artifact.id === "string" && artifact.id.trim().length > 0,
        )
        .map((artifact) => [artifact.id, artifact]),
    );

    return artifactIds.flatMap((artifactId) => {
      const artifact = artifactsById.get(artifactId);
      if (!artifact) {
        if (warnOnMissing) {
          this.logger.warn("Pending artifact missing from run manifest", {
            artifactId,
          });
        }
        return [];
      }

      return [artifact];
    });
  }

  private async hydrateArtifactsToPrompt(
    taskId: string,
    runId: string,
    artifacts: TaskRunArtifact[],
  ): Promise<ContentBlock[]> {
    if (artifacts.length === 0) {
      return [];
    }

    this.logger.debug("Hydrating prompt artifacts", {
      taskId,
      runId,
      artifactCount: artifacts.length,
      artifactNames: artifacts.map((artifact) => artifact.name),
    });

    return (
      await Promise.all(
        artifacts.map((artifact) =>
          this.hydrateArtifactToPromptBlock(taskId, runId, artifact),
        ),
      )
    ).flatMap((artifactBlock) => (artifactBlock ? [artifactBlock] : []));
  }

  private async installSkillBundleArtifacts(
    taskId: string,
    runId: string,
    artifacts: TaskRunArtifact[],
  ): Promise<void> {
    const skillBundleArtifacts = artifacts.filter(
      (artifact) => artifact.type === "skill_bundle",
    );
    if (skillBundleArtifacts.length === 0) {
      return;
    }

    this.logger.debug("Installing skill bundle artifacts", {
      taskId,
      runId,
      artifactCount: skillBundleArtifacts.length,
      artifactNames: skillBundleArtifacts.map((artifact) => artifact.name),
    });

    for (const artifact of skillBundleArtifacts) {
      await this.installSkillBundleArtifact(taskId, runId, artifact);
    }
  }

  private buildInstalledSkillPromptContext(
    contentBlocks: ContentBlock[],
    runId: string,
    artifacts: TaskRunArtifact[],
  ): LocalSkillPromptContext | null {
    if (contentBlocks.length === 0) {
      return null;
    }

    const textBlockIndex = contentBlocks.findIndex(
      (block): block is Extract<ContentBlock, { type: "text" }> =>
        block.type === "text" && block.text.trim().length > 0,
    );
    const textBlock =
      textBlockIndex === -1 ? null : contentBlocks[textBlockIndex];
    const invocation =
      textBlock?.type === "text"
        ? parseLocalSkillInvocation(textBlock.text)
        : null;

    if (invocation) {
      const hasMatchingArtifact = artifacts.some(
        (artifact) =>
          artifact.type === "skill_bundle" &&
          isSkillBundleArtifactMetadata(artifact.metadata) &&
          artifact.metadata.skill_name === invocation.skillName,
      );
      const installedSkill = hasMatchingArtifact
        ? this.installedSkillBundleInfo.get(
            this.getInstalledSkillBundleInfoKey(runId, invocation.skillName),
          )
        : undefined;
      if (installedSkill) {
        return {
          skillName: invocation.skillName,
          context: buildInstalledSkillPrompt(
            installedSkill,
            invocation.args,
            this.getCoInstalledSkillBundles(runId, invocation.skillName),
          ),
        };
      }
    }

    const messageText = contentBlocks
      .filter(
        (block): block is Extract<ContentBlock, { type: "text" }> =>
          block.type === "text",
      )
      .map((block) => block.text)
      .join("\n");
    const context = this.buildAttachedSkillsPromptContext(
      runId,
      artifacts,
      messageText,
    );
    return context ? { context } : null;
  }

  private buildAttachedSkillsPromptContext(
    runId: string,
    artifacts: TaskRunArtifact[],
    messageText: string,
  ): string | null {
    const installed = artifacts
      .filter(
        (artifact) =>
          artifact.type === "skill_bundle" &&
          isSkillBundleArtifactMetadata(artifact.metadata),
      )
      .map((artifact) =>
        isSkillBundleArtifactMetadata(artifact.metadata)
          ? artifact.metadata.skill_name
          : null,
      )
      .filter((name): name is string => typeof name === "string")
      .map((name) =>
        this.installedSkillBundleInfo.get(
          this.getInstalledSkillBundleInfoKey(runId, name),
        ),
      )
      .filter((skill): skill is InstalledSkillBundle => !!skill);

    return buildAttachedSkillsPrompt(installed, messageText);
  }

  private getCoInstalledSkillBundles(
    runId: string,
    invokedSkillName: string,
  ): InstalledSkillBundle[] {
    const prefix = `${runId}:`;
    return [...this.installedSkillBundleInfo.entries()]
      .filter(
        ([key, skill]) =>
          key.startsWith(prefix) && skill.skillName !== invokedSkillName,
      )
      .map(([, skill]) => skill)
      .sort((a, b) => a.skillName.localeCompare(b.skillName));
  }

  private getInstalledSkillBundleInfoKey(
    runId: string,
    skillName: string,
  ): string {
    return `${runId}:${skillName}`;
  }

  private async installSkillBundleArtifact(
    taskId: string,
    runId: string,
    artifact: TaskRunArtifact,
  ): Promise<void> {
    const metadata = artifact.metadata;
    if (!artifact.storage_path || !isSkillBundleArtifactMetadata(metadata)) {
      throw new Error(
        `Skill bundle artifact ${artifact.name} is missing metadata`,
      );
    }

    const skillName = metadata.skill_name;
    const expectedSha256 = metadata.content_sha256;
    const installKey = `${runId}:${expectedSha256}:${skillName}`;
    if (
      this.installedSkillBundles.has(installKey) &&
      this.installedSkillBundleInfo.has(
        this.getInstalledSkillBundleInfoKey(runId, skillName),
      )
    ) {
      return;
    }

    const inFlight = this.installingSkillBundles.get(installKey);
    if (inFlight) {
      return inFlight;
    }

    const installPromise = this.performSkillBundleInstall(
      taskId,
      runId,
      artifact,
      artifact.storage_path,
      installKey,
      skillName,
      expectedSha256,
    );
    this.installingSkillBundles.set(installKey, installPromise);
    try {
      await installPromise;
    } finally {
      this.installingSkillBundles.delete(installKey);
    }
  }

  private async performSkillBundleInstall(
    taskId: string,
    runId: string,
    artifact: TaskRunArtifact,
    storagePath: string,
    installKey: string,
    skillName: string,
    expectedSha256: string,
  ): Promise<void> {
    const data = await this.posthogAPI.downloadArtifact(
      taskId,
      runId,
      storagePath,
    );
    if (!data) {
      throw new Error(`Failed to download skill bundle ${artifact.name}`);
    }

    const buffer = Buffer.from(data);
    const actualSha256 = createHash("sha256").update(buffer).digest("hex");
    if (actualSha256 !== expectedSha256) {
      throw new Error(`Skill bundle ${skillName} failed checksum validation`);
    }

    const safeSkillName = safeArtifactFileName(skillName);
    const skillRoot = join(
      this.config.repositoryPath ?? "/tmp/workspace",
      ".posthog",
      "skills",
      runId,
      actualSha256,
      safeSkillName,
    );

    await rm(skillRoot, { recursive: true, force: true });
    await mkdir(skillRoot, { recursive: true });
    await this.extractSkillBundle(buffer, skillRoot);

    const skillDefinition = await readFile(
      join(skillRoot, "SKILL.md"),
      "utf-8",
    ).catch(() => null);
    if (!skillDefinition?.trim()) {
      throw new Error(`Skill bundle ${skillName} does not contain SKILL.md`);
    }

    const copyFailures: Array<{ destination: string; error: unknown }> = [];
    await Promise.all(
      this.getSkillInstallDirectories(safeSkillName).map(
        async (destination) => {
          try {
            await rm(destination, { recursive: true, force: true });
            await mkdir(dirname(destination), { recursive: true });
            await cp(skillRoot, destination, { recursive: true });
          } catch (error) {
            copyFailures.push({ destination, error });
          }
        },
      ),
    );
    if (copyFailures.length > 0) {
      this.logger.warn("Failed to copy skill bundle to some skill roots", {
        taskId,
        runId,
        skillName,
        failedDestinations: copyFailures.map((failure) => failure.destination),
      });
    }

    this.installedSkillBundles.add(installKey);
    this.installedSkillBundleInfo.set(
      this.getInstalledSkillBundleInfoKey(runId, skillName),
      {
        skillName,
        skillDefinition,
        contentSha256: actualSha256,
        skillRoot,
      },
    );
    this.logger.debug("Installed skill bundle artifact", {
      taskId,
      runId,
      skillName,
      contentSha256: actualSha256,
    });
  }

  private async extractSkillBundle(
    archive: Uint8Array,
    destinationRoot: string,
  ): Promise<void> {
    const entries = unzipSync(archive);
    for (const [entryName, content] of Object.entries(entries)) {
      const normalizedEntryName = entryName.replaceAll("\\", "/");
      if (
        !normalizedEntryName ||
        normalizedEntryName.endsWith("/") ||
        normalizedEntryName.startsWith("/") ||
        normalizedEntryName.split("/").includes("..")
      ) {
        continue;
      }
      // Bundles from clients that predate export-side filtering can still
      // carry ignored entries; drop them so the sandbox skill matches what
      // current clients would have uploaded.
      if (isIgnoredSkillPath(normalizedEntryName)) {
        continue;
      }

      const destinationPath = join(destinationRoot, normalizedEntryName);
      const relativeDestination = relative(destinationRoot, destinationPath);
      if (
        !relativeDestination ||
        relativeDestination.startsWith("..") ||
        isAbsolute(relativeDestination)
      ) {
        continue;
      }

      await mkdir(dirname(destinationPath), { recursive: true });
      await writeFile(destinationPath, Buffer.from(content));
    }
  }

  private getSkillInstallDirectories(skillName: string): string[] {
    const home = process.env.HOME ?? "/tmp";
    return [
      join("/scripts", "plugins", "posthog", "skills", skillName),
      join(home, ".agents", "skills", skillName),
      join(home, ".claude", "skills", skillName),
    ];
  }

  private async hydrateArtifactToPromptBlock(
    taskId: string,
    runId: string,
    artifact: TaskRunArtifact,
  ): Promise<ContentBlock | null> {
    if (!artifact.storage_path) {
      this.logger.warn("Skipping artifact without storage path", {
        taskId,
        runId,
        artifactName: artifact.name,
      });
      return null;
    }

    const data = await this.posthogAPI.downloadArtifact(
      taskId,
      runId,
      artifact.storage_path,
    );
    if (!data) {
      throw new Error(`Failed to download artifact ${artifact.name}`);
    }

    const artifactPath = attachmentFilePath(
      this.config.repositoryPath,
      runId,
      artifact,
    );
    await mkdir(dirname(artifactPath), { recursive: true });
    await writeFile(artifactPath, Buffer.from(data));

    return resourceLink(pathToFileURL(artifactPath).toString(), artifact.name, {
      ...(artifact.content_type ? { mimeType: artifact.content_type } : {}),
      ...(typeof artifact.size === "number" ? { size: artifact.size } : {}),
    });
  }

  /**
   * Put the user's skills-store skills on disk as pointer stubs before the
   * harness session starts, so it lists them like any local skill. The task
   * worker resolves the list into the run state when it builds the run, so
   * this is filesystem work only and adds no request to session start. Skill
   * bodies stay in the store and cross the PostHog MCP only when a skill is
   * invoked.
   */
  private async installStoreSkills(
    taskId: string,
    runId: string,
    runState: TaskRunState | null,
  ): Promise<void> {
    this.storeSkills = await syncStoreSkills(
      runState,
      { taskId, runId },
      this.logger,
    );
  }

  private queueSessionRefresh(
    session: ActiveSession,
    params: Record<string, unknown>,
  ): Promise<unknown> {
    const generation = ++this.refreshSessionGeneration;
    this.supersedeWaitingRefresh?.();
    let supersede: () => void = () => {};
    const turn = new Promise<void>((resolve, reject) => {
      supersede = () =>
        reject(
          new RequestError(
            -32002,
            "Cannot refresh session after a newer refresh started",
          ),
        );
      void this.runningSessionRefresh.then(() => resolve());
    });
    this.supersedeWaitingRefresh = supersede;
    return turn.then(() => {
      if (this.supersedeWaitingRefresh === supersede) {
        this.supersedeWaitingRefresh = undefined;
      }
      const running = this.refreshSession(session, params, generation);
      this.runningSessionRefresh = running.catch(() => undefined);
      return running;
    });
  }

  private invalidateSessionRefreshes(session: ActiveSession): void {
    this.closingSessions.add(session);
    this.supersedeWaitingRefresh?.();
    this.supersedeWaitingRefresh = undefined;
  }

  private assertLiveSession(session: ActiveSession): void {
    if (this.session !== session || this.closingSessions.has(session)) {
      throw new RequestError(
        -32002,
        "Cannot refresh session after the session closed",
      );
    }
  }

  private assertLatestSessionRefresh(
    session: ActiveSession,
    generation: number,
  ): void {
    this.assertLiveSession(session);
    if (generation !== this.refreshSessionGeneration) {
      throw new RequestError(
        -32002,
        "Cannot refresh session after a newer refresh started",
      );
    }
  }

  private async refreshSession(
    session: ActiveSession,
    params: Record<string, unknown>,
    generation: number,
  ): Promise<unknown> {
    this.assertLatestSessionRefresh(session, generation);
    const mcpServers = Array.isArray(params.mcpServers)
      ? params.mcpServers
      : [];
    const refreshedCredentials = Array.isArray(params.refreshedCredentials)
      ? (params.refreshedCredentials as string[])
      : [];
    const authorship =
      typeof params.authorship === "string" ? params.authorship : "";

    if (refreshedCredentials.length > 0) {
      const owner = authorship ? ` (${authorship})` : "";
      this.logger.debug(
        `Refreshed sandbox credentials${owner}: ${refreshedCredentials.join(", ")}`,
      );
    }

    // The backend refreshes the session when the acting user changes, and
    // the store skills on disk are that user's. Resync them so the previous
    // actor's skill names and descriptions do not outlive their turn.
    await this.refreshStoreSkills(
      "refresh_session",
      () => generation === this.refreshSessionGeneration,
    );
    this.assertLatestSessionRefresh(session, generation);

    if (mcpServers.length === 0) {
      return { refreshed: true };
    }

    // refresh_session replaces the session's MCP server list wholesale, and
    // Django's refresh rebuilds it from posthog + user + imported configs —
    // it can't include the relay loopback entries, whose URL and per-run
    // bearer live only here. Re-append them so a mid-run refresh (token
    // rotation, follow-up past the refresh window) doesn't silently drop
    // every relayed server from the session.
    const relayServers = this.mcpRelayServer?.mcpServers ?? [];
    const refreshedMcpServers = [
      ...mcpServers,
      ...relayServers.filter(
        (relay) =>
          !mcpServers.some((s: { name?: unknown }) => s?.name === relay.name),
      ),
    ];

    this.logger.debug("Refresh session requested", {
      serverCount: refreshedMcpServers.length,
      relayServerCount: relayServers.length,
    });

    const policies = await this.loadMcpToolPolicies(
      mcpServers as McpServerConnection[],
      this.mcpToolPolicies,
    );
    this.assertLatestSessionRefresh(session, generation);
    const refreshed = await session.clientConnection.extMethod(
      POSTHOG_METHODS.REFRESH_SESSION,
      {
        mcpServers: toAcpMcpServers(refreshedMcpServers),
        mcpToolApprovals: mcpToolApprovalsFrom(policies),
      },
    );
    this.assertLiveSession(session);
    this.mcpToolPolicies = policies;
    this.contextSelectionApiKey = posthogBearerFrom(
      mcpServers as McpServerConnection[],
    );
    return refreshed;
  }

  /**
   * Re-read the run and bring the stubs on disk in line with it. The worker
   * rewrites `store_skills` when the acting user changes, after this session
   * started, and refreshes the session right after.
   */
  private async refreshStoreSkills(
    reason: string,
    isCurrent: () => boolean = () => true,
  ): Promise<void> {
    if (!this.session) {
      return;
    }
    const { task_id: taskId, run_id: runId } = this.session.payload;
    let state: TaskRunState | undefined;
    try {
      state = (await this.posthogAPI.getTaskRun(taskId, runId))?.state;
    } catch (error) {
      this.logger.debug("Failed to fetch run state for skills store refresh", {
        reason,
        error,
      });
      return;
    }
    if (!isCurrent()) {
      return;
    }
    await this.installStoreSkills(taskId, runId, state ?? null);
  }

  private async waitForRepoReady(): Promise<void> {
    const readyFile = this.config.repoReadyFile;
    if (!readyFile) {
      this.barrierReleasedAtMs = Date.now();
      return;
    }

    const result = await waitForFile(readyFile, {
      timeoutMs: this.repoReadyTimeoutMs,
      onError: (error) => {
        this.logger.debug("Repo-ready barrier check failed", {
          readyFile,
          code: error.code,
          message: error.message,
        });
      },
    });
    this.barrierReleasedAtMs = Date.now();
    if (result.timedOut) {
      throw new Error(
        `Repository was not ready after ${result.waitedMs}ms: ${readyFile}`,
      );
    }
    this.logger.debug("Repo-ready barrier released", {
      readyFile,
      waitedMs: result.waitedMs,
    });
  }

  private async autoInitializeSession(): Promise<void> {
    const { taskId, runId, mode, projectId } = this.config;

    this.logger.debug("Auto-initializing session", { taskId, runId, mode });

    const resumeRunId = process.env.POSTHOG_RESUME_RUN_ID;
    if (resumeRunId) {
      await this.loadResumeState(taskId, resumeRunId, runId);
    }

    // Create a synthetic payload from config (no JWT needed for auto-init)
    const payload: JwtPayload = {
      task_id: taskId,
      run_id: runId,
      team_id: projectId,
      user_id: 0, // System-initiated
      distinct_id: "agent-server",
      mode,
    };

    await this.initializeSession(payload, null);
  }

  private getResumeRunId(taskRun: TaskRun | null): string | null {
    // Env var takes precedence (set by backend infra)
    const envRunId = process.env.POSTHOG_RESUME_RUN_ID;
    if (envRunId) return envRunId;

    // Fallback: read from TaskRun state (set by API when creating the run)
    if (!taskRun) return null;
    const stateRunId = taskRun.state.resume_from_run_id;
    return typeof stateRunId === "string" ? stateRunId.trim() || null : null;
  }

  private buildSessionSystemPrompt(
    prUrl?: string | null,
    runStateSystemPrompt?: ClaudeCodeConfig["systemPrompt"],
  ): string | { append: string } {
    const cloudAppend = this.buildCloudSystemPrompt(prUrl);
    const userPrompt =
      this.config.claudeCode?.systemPrompt ?? runStateSystemPrompt;
    const replySurface =
      this.productSession.replySurface ?? this.productLaunch.interactionOrigin;

    const sessionPrompt = buildCloudSessionSystemPrompt(
      cloudAppend,
      userPrompt,
      replySurface,
      getProjectWebUrl(this.config.apiUrl, this.config.projectId),
    );
    return appendClosingInstructions(sessionPrompt, this.productSession);
  }

  private buildCodexInstructions(
    systemPrompt: string | { append: string },
  ): string {
    const instructions =
      typeof systemPrompt === "string" ? systemPrompt : systemPrompt.append;
    // Codex has no command-rewrite hook (see rtk-guidance.ts), so RTK is
    // adopted through the developer instructions instead.
    return appendBenjaminGuidance(
      appendRtkGuidanceForCodex(
        appendRepositoryConventionsForCodex(instructions),
      ),
    );
  }

  /**
   * Builds the optional `claudeCode` session meta. Reasoning effort and plugins
   * are independent: effort must reach Claude even when no plugins are set, so
   * it cannot sit behind a plugins guard.
   */
  private buildClaudeCodeSessionMeta(
    runtimeAdapter: Adapter,
    disableSkills = false,
  ): { claudeCode: { options: Record<string, unknown> } } | undefined {
    const plugins = this.config.claudeCode?.plugins;
    const effort =
      runtimeAdapter === "claude" ? this.config.reasoningEffort : undefined;

    if (!plugins?.length && !effort && !disableSkills) {
      return undefined;
    }

    const options: Record<string, unknown> = {};
    if (plugins?.length) {
      options.plugins = plugins;
    }
    if (effort) {
      options.effort = effort;
    }
    if (disableSkills) {
      options.skills = [];
    }
    return { claudeCode: { options } };
  }

  private async openProductSession(
    launch: ProductLaunchConfiguration,
  ): Promise<void> {
    this.productLaunch = launch;
    this.productSession = {};
    this.productSession = await openProductSession(
      this.config.selectProduct,
      launch,
      this.posthogAPI,
      (message, error) => this.reportProductFailure(message, error),
    );
    this.detectedPrUrl = this.productSession.pullRequests?.existingUrl ?? null;
  }

  private productAutoPublishes(): boolean {
    return this.productSession.pullRequests?.autoPublish === true;
  }

  /**
   * Products such as the Slack app and the Self-driving inbox auto-publish by
   * default, and manual runs auto-publish when the user opted in (Settings → Advanced, sent as
   * autoPublish). Every other run is review-first unless the user explicitly
   * asks, and createPr=false always disables publishing.
   */
  private shouldAutoPublishCloudChanges(): boolean {
    return (
      (this.productAutoPublishes() || this.config.autoPublish === true) &&
      this.config.createPr !== false
    );
  }

  private budgetSteerMode(): "publish" | "wrap_up" {
    return this.shouldAutoPublishCloudChanges() ? "publish" : "wrap_up";
  }

  /**
   * Apply settings from run state before the first turn when launch config is
   * incomplete, and return the host-context blocks that prompt needs for them.
   */
  private async resolveActivationSettings(): Promise<string[]> {
    if (!this.session) {
      return [];
    }

    const shouldResolveReasoning =
      this.prewarmedRun && !this.warmReasoningEffortResolved;
    // A warm run's stubs were installed at prewarm time; the worker rewrites
    // the list for the activating user before it forwards the first message.
    const shouldResolveStoreSkills =
      this.prewarmedRun && !this.storeSkillsActivationResolved;
    const shouldResolveAutoPublish =
      !this.autoPublishStateResolved &&
      this.config.autoPublish !== true &&
      this.config.createPr !== false &&
      !this.productAutoPublishes();
    if (
      !shouldResolveReasoning &&
      !shouldResolveStoreSkills &&
      !shouldResolveAutoPublish
    ) {
      return [];
    }

    let state: TaskRunState | undefined;
    try {
      const run = await this.posthogAPI.getTaskRun(
        this.session.payload.task_id,
        this.session.payload.run_id,
      );
      state = run?.state;
    } catch (error) {
      // Keep the settings unresolved so a later message retries. A transient
      // control-plane failure must not prevent the first prompt from running.
      this.logger.debug("Failed to fetch activation settings", { error });
      return [];
    }

    if (shouldResolveReasoning) {
      await this.resolveWarmReasoningEffort(state);
    }
    const context: string[] = [];
    if (shouldResolveStoreSkills) {
      const { task_id: taskId, run_id: runId } = this.session.payload;
      const previousInstructions = buildStoreSkillsInstructions(
        this.storeSkills,
      );
      await this.installStoreSkills(taskId, runId, state ?? null);
      this.storeSkillsActivationResolved = true;
      const storeSkillsInstructions = buildStoreSkillsInstructions(
        this.storeSkills,
      );
      // The system prompt still carries the prewarm section, so only a changed one is worth sending.
      if (
        storeSkillsInstructions &&
        storeSkillsInstructions !== previousInstructions
      ) {
        context.push(storeSkillsInstructions.trim());
      }
      const instructions = await new AgentInstructionFiles(this.logger).sync(
        state ?? null,
        { taskId, runId },
      );
      if (instructions && instructions !== this.agentInstructions) {
        // The session read its instruction files at prewarm, before this user was known.
        context.push(instructions);
      }
      if (state) {
        this.agentInstructions = instructions;
      }
    }
    const autoPublishUpgrade = this.resolveAutoPublishFromState(state);
    if (autoPublishUpgrade) {
      context.push(autoPublishUpgrade);
    }
    return context;
  }

  private async resolveWarmReasoningEffort(
    state: TaskRunState | undefined,
  ): Promise<void> {
    if (this.warmReasoningEffortResolved || !this.session) {
      return;
    }

    const reasoningEffort = state?.reasoning_effort;
    if (typeof reasoningEffort === "string" && reasoningEffort.length > 0) {
      try {
        await this.session.clientConnection.setSessionConfigOption({
          sessionId: this.session.acpSessionId,
          configId: "effort",
          value: reasoningEffort,
        });
      } catch (error) {
        // Keep this unresolved so a later message retries, but continue with
        // the effort used to start the warm session for the current prompt.
        this.logger.warn("Failed to apply warm activation reasoning effort", {
          error,
          reasoningEffort,
        });
        return;
      }
      this.config.reasoningEffort =
        reasoningEffort as AgentServerConfig["reasoningEffort"];
      this.logger.debug("Applied warm activation reasoning effort", {
        reasoningEffort,
      });
    }
    this.warmReasoningEffortResolved = true;
  }

  /**
   * The backend persists auto-publish in run state. Recover it when an older or
   * incomplete launch path omits the CLI flag, before the agent sees its first prompt.
   */
  private resolveAutoPublishFromState(
    state: TaskRunState | undefined,
  ): string | null {
    if (this.autoPublishStateResolved) {
      return null;
    }
    if (
      this.config.autoPublish === true ||
      this.config.createPr === false ||
      this.productAutoPublishes()
    ) {
      // The boot decision already publishes (or never may) — nothing to upgrade.
      this.autoPublishStateResolved = true;
      return null;
    }
    this.autoPublishStateResolved = true;
    if (state?.auto_publish !== true) {
      return null;
    }
    this.config.autoPublish = true;
    this.logger.debug("Run upgraded to auto-publish from run state");
    return [
      "IMPORTANT — OVERRIDE PREVIOUS INSTRUCTIONS ABOUT CREATING BRANCHES/PRs.",
      "The user has auto-publish enabled for this run. The review-first cloud task instructions in your system prompt are replaced by the following:",
      "",
      this.buildCloudSystemPrompt(this.detectedPrUrl),
    ].join("\n");
  }

  private buildExistingPrCheckoutPromise(
    prUrl: string | null,
  ): Promise<ExistingPrCheckoutResult> | null {
    if (!prUrl || !this.config.repositoryPath) {
      return null;
    }
    if (!this.shouldAutoPublishCloudChanges()) {
      return null;
    }
    return checkoutExistingPullRequest({
      repositoryPath: this.config.repositoryPath,
      prUrl,
    });
  }

  private logExistingPrCheckoutResult(
    prUrl: string | null,
    result: ExistingPrCheckoutResult,
  ): void {
    if (result.status === "failed") {
      this.logger.warn(
        "Existing PR pre-checkout failed; agent will retry if needed",
        {
          prUrl,
          error: result.error,
        },
      );
    } else {
      this.logger.debug("Existing PR branch prepared before session start", {
        prUrl,
        branch: result.branch,
        alreadyActive: result.status === "already_active",
      });
    }
  }

  private getCloudTaskPrompt(): CloudTaskPrompt {
    return new CloudTaskPrompt({
      apiUrl: this.config.apiUrl,
      baseBranch: this.config.baseBranch,
      createPr: this.config.createPr,
      hasGithubToken: Boolean(resolveGithubToken()),
      identityInstructions: this.productSession.identityInstructions,
      deliveryInstructions: this.productSession.deliveryInstructions,
      gitProvider: isGitlabRun() ? "gitlab" : "github",
      projectId: this.config.projectId,
      repositoryAttached: Boolean(this.config.repositoryPath),
      shouldAutoPublish: this.shouldAutoPublishCloudChanges(),
      storeSkills: this.storeSkills,
      taskId: this.config.taskId,
      taskRepositories: this.taskRepositories,
    });
  }

  private buildDetectedPrContext(prUrl: string): string {
    return this.getCloudTaskPrompt().buildDetectedPrContext(prUrl);
  }

  private buildCloudSystemPrompt(prUrl?: string | null): string {
    return this.getCloudTaskPrompt().buildCloudSystemPrompt(
      prUrl,
      resolvePullRequestFooter(this.productSession, this.productLaunch),
    );
  }

  private async getCurrentGitBranch(): Promise<string | null> {
    if (!this.config.repositoryPath) {
      return null;
    }

    try {
      return await getCurrentBranch(this.config.repositoryPath);
    } catch (error) {
      this.logger.debug("Failed to determine current git branch", {
        repositoryPath: this.config.repositoryPath,
        error,
      });
      return null;
    }
  }

  private async getCurrentCheckout(): Promise<OwnedBranch | null> {
    const branch = await this.getCurrentGitBranch();
    if (!branch || !this.config.repositoryPath) return null;
    let repository: string | null = null;
    try {
      repository = parseRemoteRepository(
        await getRemoteUrl(this.config.repositoryPath),
      );
    } catch (error) {
      this.logger.debug("Failed to determine git origin", {
        repositoryPath: this.config.repositoryPath,
        error,
      });
    }
    return { repository, branch };
  }

  private async syncCloudBranchMetadata(payload: JwtPayload): Promise<void> {
    const branchName = await this.getCurrentGitBranch();
    if (!branchName || branchName === this.lastReportedBranch) {
      return;
    }

    try {
      await this.posthogAPI.updateTaskRun(payload.task_id, payload.run_id, {
        branch: branchName,
        output: { head_branch: branchName },
      });
      this.lastReportedBranch = branchName;
    } catch (error) {
      this.logger.debug("Failed to attach current branch to task run", {
        taskId: payload.task_id,
        runId: payload.run_id,
        branchName,
        error,
      });
    }
  }

  /**
   * Ends the run's telemetry (root span + final flush) at the in-sandbox
   * terminal point of a background run. Sandbox teardown cannot be relied on
   * for this: agent-server is an exec'd process inside the sandbox, so
   * `docker stop` signals only the container's PID 1 and Modal terminate is
   * immediate — the SIGTERM handler (and thus cleanupSession) never runs, and
   * an unended root span would never export. Once the background prompt
   * settles the run is over in-sandbox; the workflow marks the terminal
   * status and destroys the sandbox right after.
   */
  private async finalizeRunTelemetry(payload: JwtPayload): Promise<void> {
    if (this.getEffectiveMode(payload) !== "background") return;
    try {
      await this.session?.telemetry?.shutdown();
    } catch (error) {
      this.logger.debug("Failed to finalize run telemetry", error);
    }
  }

  private async signalTaskComplete(
    payload: JwtPayload,
    stopReason: string,
    errorMessage?: string,
    options?: { errorCategory?: AgentErrorClassification },
  ): Promise<void> {
    errorMessage = redactSecrets(errorMessage);
    const currentSession = this.session;
    const sessionMatchesRun = currentSession?.payload.run_id === payload.run_id;
    const terminalErrorMessage = errorMessage ?? "Agent error";
    const persistedErrorMessage = options?.errorCategory
      ? `${options.errorCategory}: ${errorMessage ?? "Agent error"}`
      : terminalErrorMessage;
    // The terminal event can trigger teardown before the status PATCH reaches Django.
    if (stopReason === "error" && sessionMatchesRun) {
      await this.upstreamRetryReports.get(currentSession);
    }
    // The Django drain reads this contract from the S3 log. Enqueue it before
    // the flush so the drain can report the safe classified cause.
    if (stopReason === "error" && (!currentSession || sessionMatchesRun)) {
      this.enqueueTaskTerminalEvent(POSTHOG_NOTIFICATIONS.ERROR, {
        source: "agent_server",
        stopReason,
        message: terminalErrorMessage,
        error: terminalErrorMessage,
        errorCategory: options?.errorCategory,
        error_category: options?.errorCategory,
      });
    }

    if (sessionMatchesRun) {
      try {
        await currentSession.logWriter.flush(payload.run_id, {
          coalesce: true,
        });
      } catch (error) {
        this.logger.debug("Failed to flush session logs before completion", {
          taskId: payload.task_id,
          runId: payload.run_id,
          error,
        });
      }
    }

    if (stopReason !== "error") {
      this.logger.debug("Skipping status update for non-error stop reason", {
        stopReason,
      });
      return;
    }

    const status = "failed";

    try {
      await this.posthogAPI.updateTaskRun(payload.task_id, payload.run_id, {
        status,
        error_message: persistedErrorMessage,
        ...(options?.errorCategory
          ? { error_type: options.errorCategory }
          : {}),
        state: { agent_version: this.agentVersion },
      });
      this.logger.debug("Task completion signaled", { status, stopReason });
    } catch (error) {
      this.logger.error("Failed to signal task completion", error);
    } finally {
      if (
        (!currentSession || sessionMatchesRun) &&
        this.session === currentSession
      ) {
        await this.emitRtkSavings();
        if (this.session === currentSession) {
          await this.eventStreamSender?.stop();
        }
      }
      // The run is terminal and the sandbox is torn down right after — and
      // teardown kills this exec'd process without SIGTERM, so this is the
      // last chance to end the root span and drain the OTel queues. The
      // error mirror was appended above, so the root span exports as ERROR.
      if (sessionMatchesRun) {
        await currentSession.telemetry?.shutdown().catch(() => {});
      }
    }
  }

  private enqueueTaskTerminalEvent(
    method:
      | typeof POSTHOG_NOTIFICATIONS.TASK_COMPLETE
      | typeof POSTHOG_NOTIFICATIONS.ERROR,
    params: Record<string, unknown>,
  ): void {
    const entry = {
      type: "notification" as const,
      timestamp: new Date().toISOString(),
      notification: {
        jsonrpc: "2.0" as const,
        method,
        params,
      },
    };
    this.eventStreamSender?.enqueue(entry);
    // Persist to the session log too: the Django drain reads the terminal event
    // from the S3 log to report the real cause of a failed run, and only the
    // SessionLogWriter feeds that log. appendRawLine wraps the bare notification
    // in the same {type, timestamp, notification} envelope the drain parses, and
    // forwards it to the OTel sink — so telemetry still records the failed run
    // without a second append here.
    this.session?.logWriter.appendRawLine(
      this.session.payload.run_id,
      JSON.stringify(entry.notification),
    );
  }

  private configureEnvironment(input: GatewayEnvInput = {}): GatewayEnv {
    const gatewayEnv = buildGatewayEnv(this.config, input, this.logger);
    this.exportServerEnvironment();

    // Task-specific gateway config is returned rather than written to
    // process.env so that concurrent sessions do not clobber each other's
    // gateway URL, auth token, or custom headers.
    return gatewayEnv;
  }

  private exportServerEnvironment(): void {
    const { apiKey, apiUrl, projectId } = this.config;

    // Server-level constants that don't vary per task — safe to keep in
    // process.env so spawned tools (PostHog MCP, workspace-server, etc.) can
    // reach the PostHog API without explicit threading.
    Object.assign(process.env, {
      POSTHOG_API_KEY: apiKey,
      POSTHOG_API_URL: apiUrl,
      POSTHOG_API_HOST: apiUrl,
      POSTHOG_AUTH_HEADER: `Bearer ${apiKey}`,
      POSTHOG_PROJECT_ID: String(projectId),
    });
  }

  private handleProductQuestion(
    params: RequestPermissionRequest,
    handleQuestions: NonNullable<SessionBehavior["handleQuestions"]>,
  ): RequestPermissionResponse {
    const response = handleQuestions(
      readQuestionRequest(params.toolCall._meta?.questions),
    );
    if (response.awaitingReply) {
      this.questionAwaitingReply = true;
    }
    return {
      outcome: { outcome: "cancelled" },
      _meta: { message: response.message },
    };
  }

  private shouldBlockPublishPermission(
    params: RequestPermissionRequest,
  ): boolean {
    if (this.config.createPr !== false) {
      return false;
    }

    const meta =
      params.toolCall?._meta &&
      typeof params.toolCall._meta === "object" &&
      !Array.isArray(params.toolCall._meta)
        ? (params.toolCall._meta as Record<string, unknown>)
        : null;
    const rawInput =
      params.toolCall?.rawInput &&
      typeof params.toolCall.rawInput === "object" &&
      !Array.isArray(params.toolCall.rawInput)
        ? (params.toolCall.rawInput as Record<string, unknown>)
        : null;
    const toolName = typeof meta?.toolName === "string" ? meta.toolName : null;
    const command =
      typeof rawInput?.command === "string" ? rawInput.command : null;

    return Boolean(
      toolName &&
        (toolName === "Bash" || toolName.includes("bash")) &&
        command &&
        /\bgit\s+push\b|\bgh\s+pr\s+(create|edit|ready|merge)\b/.test(command),
    );
  }

  private readPermissionMcpDescriptor(
    params: RequestPermissionRequest,
  ): { server: string; tool: string } | undefined {
    const descriptor = readMcpToolDescriptor(params.toolCall?._meta);
    if (descriptor) return descriptor;

    const rawInput = params.toolCall?.rawInput as
      | { toolName?: unknown }
      | undefined;
    return typeof rawInput?.toolName === "string"
      ? parseMcpToolName(rawInput.toolName)
      : undefined;
  }

  private matchesPostHogExecPermissionRequest(
    params: RequestPermissionRequest,
  ): string | null {
    const descriptor = this.readPermissionMcpDescriptor(params);
    if (!descriptor || !isPostHogExecDescriptor(descriptor)) return null;

    const subTool = extractPostHogSubTool(params.toolCall?.rawInput);
    return subTool &&
      matchesPostHogExecPermission(subTool, this.posthogExecPermissionRegex)
      ? subTool
      : null;
  }

  private createCloudClient(payload: JwtPayload) {
    const mode = this.getEffectiveMode(payload);
    const interactionOrigin = this.productLaunch.interactionOrigin;

    return {
      requestPermission: async (
        params: RequestPermissionRequest,
      ): Promise<RequestPermissionResponse> => {
        this.logger.debug("Permission request", {
          mode,
          interactionOrigin,
          kind: params.toolCall?.kind,
          options: params.options,
        });

        const allowOption = params.options.find(
          (o) => o.kind === "allow_once" || o.kind === "allow_always",
        );
        const selectedOptionId =
          allowOption?.optionId ?? params.options[0].optionId;

        const codeToolKind = params.toolCall?._meta?.codeToolKind;
        const isPlanApproval = params.toolCall?.kind === "switch_mode";

        if (
          codeToolKind === "question" &&
          this.productSession.handleQuestions
        ) {
          return this.handleProductQuestion(
            params,
            this.productSession.handleQuestions,
          );
        }

        // Tools on relayed MCP servers execute on the user's machine with
        // their local privileges: always ask, regardless of permission mode
        // (docs/CLOUD-MCP-RELAY.md). Without a reachable client, deny rather
        // than auto-approve.
        {
          // Read the MCP server through the adapter-neutral `_meta.posthog`
          // channel (codex writes `_meta.posthog.mcp`, Claude writes the legacy
          // `_meta.claudeCode.toolName`; readMcpToolDescriptor handles both),
          // falling back to Claude's `rawInput.toolName`. Keying off only the
          // Claude channel would silently skip this gate for codex and let a
          // relayed tool auto-run in non-asking modes.
          const mcpServerName =
            this.readPermissionMcpDescriptor(params)?.server;
          // Codex reports the key the adapter registered the server under:
          // the raw name sanitized, plus a numeric suffix when another
          // server's name sanitized to the same base. The matcher accepts
          // every form the assignment can produce, because missing any of
          // them loses the relayed server's always-ask guarantee.
          if (
            mcpServerName &&
            (this.config.relayMcpServers ?? []).some((name) =>
              codexKeyMatchesMcpServerName(mcpServerName, name),
            )
          ) {
            if (mode !== "background" && this.hasReachableClient()) {
              return this.relayPermissionToClient(params);
            }
            return {
              outcome: { outcome: "cancelled" as const },
              _meta: {
                message:
                  "This tool runs on the user's machine via the MCP relay and " +
                  "requires their explicit approval, but no client is available " +
                  "to approve it. Do NOT retry; tell the user what you wanted to do.",
              },
            };
          }
        }

        // The gateway proxy rejects a needs_approval tool until it is approved
        // in PostHog, so auto-approving here would only produce a failed call.
        const gatedMcpTool = this.needsApprovalMcpTool(params);
        if (gatedMcpTool) {
          if (mode !== "background" && this.hasReachableClient()) {
            return this.relayMcpToolApproval(params, gatedMcpTool);
          }
          return mcpToolApprovalCancel(
            gatedMcpTool,
            "no user is available to approve it",
          );
        }

        const posthogExecSubTool =
          this.matchesPostHogExecPermissionRequest(params);
        if (mode !== "background" && posthogExecSubTool) {
          const isClaudeCodeRequest = Boolean(
            params.toolCall?._meta?.claudeCode,
          );
          const relayParams = {
            ...params,
            options: isClaudeCodeRequest
              ? params.options
              : params.options.filter(
                  (option) => option.kind !== "allow_always",
                ),
          };
          this.logger.debug("Relaying configured PostHog exec permission", {
            subTool: posthogExecSubTool,
            sessionPermissionMode: this.getSessionPermissionMode(),
          });
          return this.relayPermissionToClient(relayParams);
        }

        // Relay permission requests to the connected client when:
        // - Plan approvals: always relay because they gate autonomy changes
        //   that require human confirmation (buffered until desktop connects)
        // - Questions: relay when any client can receive and answer them
        // - Edit/bash in "default" mode: relay for manual approval
        // Other modes auto-approve. No client connected → auto-approve
        // (except plan approvals, which wait for a desktop, and questions,
        // which are parked for the user instead of being answered blindly).
        {
          const isQuestion = codeToolKind === "question";
          const sessionPermissionMode = this.getSessionPermissionMode();
          const needsDesktopApproval = this.shouldRelayPermissionToClient(
            sessionPermissionMode,
          );

          const hasReachableClient = this.hasReachableClient();

          // A background run has no human to answer a relayed approval
          // (hasDesktopConnected is true from the event-relay reader), so
          // auto-approve non-question permissions rather than hang on them.
          // Questions are parked (cancelled with message) below so the model
          // does not pick an answer on the user's behalf.
          if (
            mode !== "background" &&
            (isPlanApproval ||
              (isQuestion && hasReachableClient) ||
              (needsDesktopApproval && this.session?.hasDesktopConnected))
          ) {
            this.logger.debug("Relaying permission request", {
              kind: params.toolCall?.kind,
              isQuestion,
              hasDesktopConnected: this.session?.hasDesktopConnected ?? false,
              hasReachableClient,
              sessionPermissionMode,
            });
            return this.relayPermissionToClient(params);
          }

          // A question that cannot be relayed must never fall through to
          // auto-approve: the auto-selected option carries no answers, so the
          // tool would fail with "User did not provide answers" and the model
          // would answer on the user's behalf. Park it for the user instead.
          if (isQuestion) {
            return {
              outcome: { outcome: "cancelled" as const },
              _meta: {
                message:
                  "No user is available to answer this question right now. " +
                  "Do NOT pick an answer yourself and do NOT re-ask via this tool. " +
                  "Restate the question and its options in your response, then end " +
                  "your turn so the user can answer when they are back.",
              },
            };
          }
        }

        if (this.shouldBlockPublishPermission(params)) {
          return {
            outcome: { outcome: "cancelled" },
            _meta: {
              message:
                "This run is configured to stop before publishing. Publishing is disabled for this run, even if the user invokes a skill. Do not retry this push or pull request update here. Explain that publishing must be enabled for this run.",
            },
          };
        }

        return {
          outcome: {
            outcome: "selected" as const,
            optionId: selectedOptionId,
          },
        };
      },
      extNotification: async (
        method: string,
        params: Record<string, unknown>,
      ) => {
        if (
          method === POSTHOG_NOTIFICATIONS.STATUS &&
          (params.status === "sdk_initialization" ||
            params.status === "setup_hooks")
        ) {
          this.initializationPhase = params.status;
        }
        this.logger.debug("Extension notification", { method, params });
      },
      sessionUpdate: async (params: {
        sessionId: string;
        update?: Record<string, unknown>;
      }) => {
        // Track permission mode changes for relay decisions
        if (
          params.update?.sessionUpdate === "current_mode_update" &&
          typeof params.update?.currentModeId === "string" &&
          this.session
        ) {
          this.session.permissionMode = params.update
            .currentModeId as PermissionMode;
          this.logger.debug("Permission mode updated", {
            mode: params.update.currentModeId,
          });
        }

        this.maybeAttachCreatedPr(payload, params.update);
      },
    };
  }

  private async relayAgentResponse(
    payload: JwtPayload,
    messageId?: string,
    traceId?: string | null,
  ): Promise<void> {
    if (!this.session) {
      return;
    }

    if (this.questionAwaitingReply) {
      this.questionAwaitingReply = false;
      return;
    }

    try {
      await this.session.logWriter.flush(payload.run_id, { coalesce: true });
    } catch (error) {
      this.logger.debug("Failed to flush logs before relaying the reply", {
        taskId: payload.task_id,
        runId: payload.run_id,
        error,
      });
    }

    const message = this.session.logWriter.getFullAgentResponse(payload.run_id);
    if (!message) {
      this.logger.debug("No agent message found to relay", {
        taskId: payload.task_id,
        runId: payload.run_id,
        sessionRegistered: this.session.logWriter.isRegistered(payload.run_id),
      });
      return;
    }

    // Ordered assistant text blocks (one per message between tool calls).
    // The backend picks the last entry — the post-last-tool-use answer — so
    // Slack no longer sees the "Let me check…" narration. `message` stays as
    // the joined fallback for backends that don't understand `text_parts`.
    const messageParts = this.session.logWriter.getAgentResponseParts(
      payload.run_id,
    );

    try {
      await this.posthogAPI.relayMessage(
        payload.task_id,
        payload.run_id,
        message,
        messageParts,
        messageId,
        traceId,
      );
    } catch (error) {
      this.reportProductFailure("Failed to relay the agent reply", error, {
        messageId,
      });
    }
  }

  private reportProductFailure(
    message: string,
    error: unknown,
    details: Record<string, unknown> = {},
  ): void {
    const data = {
      taskId: this.config.taskId,
      runId: this.config.runId,
      error: getErrorMessage(error),
      ...details,
    };
    this.logger.error(message, data);
    this.emitConsoleLog("error", "product", message, data);
  }

  private maybeAttachCreatedPr(
    payload: JwtPayload,
    update: Record<string, unknown> | undefined,
  ): void {
    if (!update) return;
    for (const prUrl of findPrUrls(JSON.stringify(update))) {
      if (this.evaluatedPrUrls.has(prUrl)) continue;
      this.evaluatedPrUrls.add(prUrl);
      // Chain so attributions run in detection order; later PRs append after earlier ones.
      this.prAttributionChain = this.prAttributionChain
        .catch(() => {})
        .then(() => this.attachPrIfCreatedThisRun(payload, prUrl));
    }
  }

  private async attachPrIfCreatedThisRun(
    payload: JwtPayload,
    prUrl: string,
  ): Promise<void> {
    // Already the attributed PR (e.g. seeded from a Slack notification, or re-detected).
    if (prUrl === this.detectedPrUrl) return;

    let attribution: PrAttribution;
    let ghLogin: string | null;
    let checkout: OwnedBranch | null;
    let freshOutput: Record<string, unknown> | null;
    try {
      const gitlabMr = parseGitlabMergeRequestUrl(prUrl);
      [attribution, ghLogin, checkout, freshOutput] = await Promise.all([
        gitlabMr
          ? this.fetchGitlabMrAttribution(gitlabMr.projectPath, gitlabMr.iid)
          : this.fetchPrAttribution(prUrl),
        gitlabMr ? this.fetchGitlabLogin() : this.fetchGhLogin(),
        this.getCurrentCheckout(),
        this.posthogAPI
          .getTaskRun(payload.task_id, payload.run_id)
          .then((run) => run.output ?? null)
          .catch(() => null),
      ]);
    } catch (err) {
      this.logger.debug("PR attribution lookup failed", {
        runId: payload.run_id,
        prUrl,
        error: err,
      });
      return;
    }

    const ownedBranches = [
      ...(checkout ? [checkout] : []),
      ...ownedBranchesFromOutput(freshOutput),
    ];
    // Bot-authored runs hold a GitHub App installation token, which can't read
    // `gh api user`, so ghLogin is null there and the head-branch match is what proves
    // ownership. User-authored runs carry the actor's own token and do resolve a login.
    const owned = wasCreatedByThisRun({
      createdAt: attribution.createdAt,
      nowMs: Date.now(),
      author: attribution.author,
      ghLogin,
      prRepository: parsePrRepository(prUrl),
      headRefName: attribution.headRefName,
      isCrossRepository: attribution.isCrossRepository,
      ownedBranches,
      baseBranch: this.config.baseBranch ?? null,
    });
    if (!owned) {
      // Keep the evidence available for diagnosing wrongly rejected PRs without
      // surfacing every unrelated PR URL found in routine agent output.
      this.logger.debug(
        "PR seen in output is not this run's, skipping attribution",
        {
          runId: payload.run_id,
          prUrl,
          createdAt: attribution.createdAt,
          author: attribution.author,
          ghLogin,
          headRefName: attribution.headRefName,
          isCrossRepository: attribution.isCrossRepository,
          ownedBranches,
        },
      );
      return;
    }

    this.detectedPrUrl = prUrl;

    try {
      const urls = mergePrUrls(readPrUrls(freshOutput), [prUrl]);
      await this.posthogAPI.updateTaskRun(payload.task_id, payload.run_id, {
        output: buildPrOutput(freshOutput, urls),
      });
      this.logger.debug("Attributed created PR to task run", {
        taskId: payload.task_id,
        runId: payload.run_id,
        prUrl,
      });
    } catch (err) {
      this.logger.error("Failed to attach PR URL to task run", {
        taskId: payload.task_id,
        runId: payload.run_id,
        prUrl,
        error: err,
      });
    }
  }

  /** Env for a `gh` call that must run as the *current* actor. Prefers the live
   *  sandbox token (rewritten on an actor transition) over the process env
   *  (frozen at launch); returns undefined when unmanaged (local/desktop) so
   *  execGh falls back to the process env. */
  private ghActorEnv(): Record<string, string> | undefined {
    const token = resolveGithubToken();
    return token === undefined ? undefined : ghTokenEnv(token);
  }

  private async fetchPrAttribution(prUrl: string): Promise<PrAttribution> {
    const unknown: PrAttribution = {
      createdAt: null,
      author: null,
      headRefName: null,
      isCrossRepository: null,
    };
    const res = await execGh(
      [
        "pr",
        "view",
        prUrl,
        "--json",
        "createdAt,author,headRefName,isCrossRepository",
      ],
      {
        cwd: this.config.repositoryPath,
        timeoutMs: 10_000,
        env: this.ghActorEnv(),
      },
    );
    if (res.exitCode !== 0) return unknown;
    try {
      const data = JSON.parse(res.stdout) as {
        createdAt?: string;
        author?: { login?: string };
        headRefName?: string;
        isCrossRepository?: boolean;
      };
      return {
        createdAt: data.createdAt ?? null,
        author: data.author?.login ?? null,
        headRefName: data.headRefName ?? null,
        isCrossRepository:
          typeof data.isCrossRepository === "boolean"
            ? data.isCrossRepository
            : null,
      };
    } catch {
      return unknown;
    }
  }

  private async fetchGitlabMrAttribution(
    projectPath: string,
    iid: number,
  ): Promise<PrAttribution> {
    const unknown: PrAttribution = {
      createdAt: null,
      author: null,
      headRefName: null,
      isCrossRepository: null,
    };
    const client = resolveGitlabClient();
    if (!client) return unknown;
    try {
      const mr = await getGitlabMergeRequest(client, projectPath, iid);
      return {
        createdAt: mr.created_at,
        author: mr.author_username,
        headRefName: mr.source_branch,
        isCrossRepository:
          mr.source_project_id !== null && mr.target_project_id !== null
            ? mr.source_project_id !== mr.target_project_id
            : null,
      };
    } catch {
      return unknown;
    }
  }

  private gitlabLoginPromise: Promise<string | null> | null = null;

  private fetchGitlabLogin(): Promise<string | null> {
    if (this.gitlabLoginPromise !== null) return this.gitlabLoginPromise;
    const client = resolveGitlabClient();
    if (!client) return Promise.resolve(null);
    this.gitlabLoginPromise = getGitlabCurrentUsername(client)
      .then((login) => {
        if (!login) this.gitlabLoginPromise = null;
        return login;
      })
      .catch(() => {
        this.gitlabLoginPromise = null;
        return null;
      });
    return this.gitlabLoginPromise;
  }

  private ghLoginPromise: Promise<string | null> | null = null;
  private ghLoginToken: string | undefined;

  private fetchGhLogin(): Promise<string | null> {
    // Key the memoized login on the live token: an actor transition rebinds
    // /tmp/agent-env, so a cached login would otherwise attribute the new actor's
    // work to the previous one (or reject their PR).
    const token = resolveGithubToken();
    if (this.ghLoginPromise !== null && this.ghLoginToken === token) {
      return this.ghLoginPromise;
    }
    this.ghLoginToken = token;
    this.ghLoginPromise = execGh(["api", "user", "--jq", ".login"], {
      cwd: this.config.repositoryPath,
      timeoutMs: 10_000,
      env: token === undefined ? undefined : ghTokenEnv(token),
    })
      .then((res) => {
        const login = res.exitCode === 0 ? res.stdout.trim() : "";
        if (!login) this.ghLoginPromise = null;
        return login || null;
      })
      .catch(() => {
        this.ghLoginPromise = null;
        return null;
      });
    return this.ghLoginPromise;
  }

  private async cleanupSession({
    completeEventStream = false,
  }: {
    completeEventStream?: boolean;
  } = {}): Promise<void> {
    if (!this.session) return;

    this.invalidateSessionRefreshes(this.session);
    this.logger.debug("Cleaning up session");
    this.upstreamRetryControllers.get(this.session)?.abort();

    try {
      await this.session.logWriter.flush(this.session.payload.run_id, {
        coalesce: true,
        retry: true,
      });
    } catch (error) {
      this.logger.error("Failed to flush session logs", error);
    }

    if (this.mcpRelayServer) {
      await this.mcpRelayServer.stop();
      this.mcpRelayServer = null;
    }

    // Drain pending permissions before ACP cleanup to avoid deadlocks —
    // cleanup may await operations that are blocked on a permission response.
    for (const [, pending] of this.pendingPermissions) {
      pending.resolve({
        response: {
          outcome: { outcome: "selected", optionId: "reject" },
          _meta: { customInput: "Session is shutting down." },
        },
      });
    }
    this.pendingPermissions.clear();

    try {
      await this.session.acpConnection.cleanup();
    } catch (error) {
      this.logger.error("Failed to cleanup ACP connection", error);
    }

    if (this.session.sseController) {
      this.session.sseController.close();
    }

    if (completeEventStream) {
      await this.emitRtkSavings();
      await withTimeout(
        this.eventStreamSender?.stop() ?? Promise.resolve(),
        3_000,
      );
    }

    // Shutdown ends open spans and flushes batched records; without it,
    // sandbox teardown races the OTel batch delay and drops the tail of the
    // run's telemetry.
    try {
      await this.session.telemetry?.shutdown();
    } catch (error) {
      this.logger.error("Failed to shut down OTel run telemetry", error);
    }

    this.pendingEvents = [];
    this.preSessionEvents = [];
    this.lastReportedBranch = null;
    // Run usage is per run: a later session on this instance (e.g. a resume
    // with a different run_id) must not inherit the previous run's totals.
    this.runUsage = new RunUsageAccumulator();
    this.runUsageRunId = null;
    this.lastBudgetSnapshot = undefined;
    this.lastPersistedBudgetKey = undefined;
    this.budgetPersistInFlightKey = undefined;
    this.session = null;
  }

  private async emitRtkSavings(): Promise<void> {
    if (!this.eventStreamSender || this.rtkSavingsAttempted) return;
    this.rtkSavingsAttempted = true;

    try {
      const notification = await createRtkSavingsNotification({
        taskId: this.config.taskId,
        runId: this.config.runId,
        teamId: this.config.projectId,
        runtimeAdapter: this.config.runtimeAdapter,
        model: this.config.model,
        resolveSavings: this.config.resolveRtkSavings,
      });
      if (notification) {
        this.eventStreamSender.enqueue(notification);
      }
    } catch (error) {
      this.logger.debug("Failed to emit rtk savings", { error });
    }
  }

  /**
   * Accumulates a settled turn's token usage into the run total and reports it
   * to the backend, merged into `TaskRun.state.token_usage`. Best-effort: a
   * reporting failure must never affect the turn outcome.
   */
  private recordTurnUsage(
    usage: PromptResponse["usage"],
    payload = this.session?.payload,
  ): Promise<void> {
    if (!payload || this.session?.payload.run_id !== payload.run_id) {
      return Promise.resolve();
    }
    if (this.runUsageRunId !== payload.run_id) {
      this.runUsage = new RunUsageAccumulator();
      this.runUsageRunId = payload.run_id;
    }
    if (!this.runUsage.add(usage)) return Promise.resolve();
    return reportRunUsage(
      this.runUsage,
      this.posthogAPI,
      payload.task_id,
      payload.run_id,
      this.logger,
      this.lastBudgetSnapshot && { budget_guard: this.lastBudgetSnapshot },
    );
  }

  private lastBudgetSnapshot: Record<string, unknown> | undefined;
  private lastPersistedBudgetKey: string | undefined;
  private budgetPersistInFlightKey: string | undefined;

  private persistBudgetSnapshotIfChanged(
    budget: Record<string, unknown>,
  ): void {
    const payload = this.session?.payload;
    if (!payload) return;
    const key = JSON.stringify([payload.run_id, budget.stage, budget.steers]);
    if (
      key === this.lastPersistedBudgetKey ||
      key === this.budgetPersistInFlightKey
    ) {
      return;
    }
    this.budgetPersistInFlightKey = key;
    this.posthogAPI
      .updateTaskRun(
        payload.task_id,
        payload.run_id,
        { state: { budget_guard: budget } },
        AbortSignal.timeout(30_000),
      )
      .then(() => {
        this.lastPersistedBudgetKey = key;
      })
      .catch((error: unknown) => {
        this.logger.debug("Failed to persist the budget snapshot", { error });
      })
      .finally(() => {
        if (this.budgetPersistInFlightKey === key) {
          this.budgetPersistInFlightKey = undefined;
        }
      });
  }

  private handleAcpTransportMessage(message: unknown, eventId?: string): void {
    if (
      this.session &&
      typeof message === "object" &&
      message !== null &&
      "method" in message &&
      message.method === POSTHOG_NOTIFICATIONS.CONVERSATION_CLEARED
    ) {
      this.session.contextSelection.resetHistory();
    }
    if (
      this.session &&
      typeof message === "object" &&
      message !== null &&
      "method" in message &&
      message.method === POSTHOG_NOTIFICATIONS.COMPACT_BOUNDARY
    ) {
      this.session.contextSelection.forgetInjected();
    }
    const budget = budgetSnapshotFromUsageUpdate(message);
    if (budget) {
      this.lastBudgetSnapshot = budget;
      this.persistBudgetSnapshotIfChanged(budget);
    }
    if (isTurnCompleteNotification(message)) {
      if (this.suppressAdapterTurnComplete) {
        return;
      }
      this.adapterEmittedTurnComplete = true;
    }
    const event = {
      type: "notification",
      timestamp: new Date().toISOString(),
      ...(eventId ? { event_id: eventId } : {}),
      notification: message,
    };
    if (!this.session) {
      this.preSessionEvents.push(event);
      return;
    }
    this.broadcastEvent(event);
  }

  /** The turn's gateway trace id: the one the Claude adapter reports via
   * `PromptResponse._meta`, else the run id the codex headers stamped. */
  private turnTraceId(result: PromptResponse): string | null {
    const traceId = (result._meta as { traceId?: unknown } | undefined)
      ?.traceId;
    return typeof traceId === "string" ? traceId : this.stampedRunTraceId;
  }

  private broadcastTurnComplete(
    stopReason: string,
    traceId: string | null = null,
  ): void {
    if (!this.session) return;
    if (this.adapterEmittedTurnComplete) {
      this.adapterEmittedTurnComplete = false;
      return;
    }
    this.broadcastAndPersistNotification({
      jsonrpc: "2.0",
      method: POSTHOG_NOTIFICATIONS.TURN_COMPLETE,
      params: {
        sessionId: this.session.acpSessionId,
        stopReason,
        ...(traceId ? { traceId } : {}),
      },
    });
  }

  private broadcastAndPersistNotification(
    notification: Record<string, unknown>,
  ): void {
    if (!this.session) return;
    const eventId = this.nextEventId();
    this.broadcastEvent({
      type: "notification",
      timestamp: new Date().toISOString(),
      event_id: eventId,
      notification,
    });
    this.session.logWriter.appendRawLine(
      this.session.payload.run_id,
      JSON.stringify(notification),
      eventId,
    );
  }

  private broadcastEvent(event: Record<string, unknown>): void {
    for (const redacted of this.eventRedactor.redact(event)) {
      this.deliverEvent(redacted);
    }
  }

  private deliverEvent(event: Record<string, unknown>): void {
    this.eventStreamSender?.enqueue(event);

    const controller =
      this.session?.sseController ?? this.initializingSseController;
    if (controller) {
      this.sendSseEvent(controller, event);
    } else if (!this.eventStreamSender) {
      // Buffers events raised before a session exists yet (e.g. an MCP relay
      // request fired the instant the client subprocess starts, ahead of
      // `this.session` assignment) or before its SSE controller attaches.
      this.pendingEvents.push(event);
    }
  }

  private emitFirstCommandDispatched(): void {
    if (!this.session) return;
    const runId = this.session.payload.run_id;
    if (this.commandDispatchedRunId === runId) return;
    this.commandDispatchedRunId = runId;
    this.broadcastAndPersistNotification({
      jsonrpc: "2.0" as const,
      method: POSTHOG_NOTIFICATIONS.COMMAND_DISPATCHED,
      params: {},
    });
  }

  private flushPreSessionEvents(): void {
    if (!this.session || this.preSessionEvents.length === 0) return;
    const events = this.preSessionEvents;
    this.preSessionEvents = [];
    for (const event of events) {
      this.broadcastEvent(event);
    }
  }

  private replayPendingEvents(): void {
    if (!this.session?.sseController || this.pendingEvents.length === 0) return;
    const events = this.pendingEvents;
    this.pendingEvents = [];
    for (const event of events) {
      this.sendSseEvent(this.session.sseController, event);
    }
  }

  private sendSseEvent(controller: SseController, data: unknown): void {
    try {
      controller.send(data);
    } catch {
      this.detachSseController(controller);
    }
  }

  /** Ask about a needs_approval MCP tool and save an allow to PostHog, only when the run's own user confirms it, so the proxy accepts the call. */
  private async relayMcpToolApproval(
    params: RequestPermissionRequest,
    policy: McpToolPolicy,
  ): Promise<RequestPermissionResponse> {
    const { response, answeredByUserId, confirmPersistentApproval } =
      await this.awaitPermissionAnswer({
        ...params,
        toolCall: {
          ...params.toolCall,
          _meta: { ...params.toolCall._meta, persistsApproval: true },
        },
        // Clients hide "always" options by default, so the saving allow is
        // the plain allow, relabeled.
        options: params.options.flatMap((option) => {
          if (option.kind === "allow_always") return [];
          if (option.kind === "allow_once") {
            return [
              { ...option, name: "Yes, and approve this tool in PostHog" },
            ];
          }
          return [option];
        }),
      });
    const selected = params.options.find(
      (option) => option.optionId === response.outcome.optionId,
    );
    if (selected?.kind !== "allow_once") {
      return response;
    }
    if (!confirmPersistentApproval) {
      return mcpToolApprovalCancel(
        policy,
        "the answer did not confirm saving the approval",
      );
    }
    const runUserId = await this.posthogAPI.getUserId();
    if (answeredByUserId !== runUserId) {
      return mcpToolApprovalCancel(
        policy,
        "only the user this run acts as can approve it",
      );
    }
    try {
      await this.posthogAPI.approveMcpTool(
        policy.installationId,
        policy.toolName,
      );
    } catch (error) {
      this.logger.warn("Failed to record MCP tool approval", {
        installationId: policy.installationId,
        toolName: policy.toolName,
        error: getErrorMessage(error),
      });
      return mcpToolApprovalCancel(
        policy,
        "the approval could not be saved (on a shared connection, only its owner can approve tools)",
      );
    }
    policy.approvalState = "approved";
    return response;
  }

  /**
   * Relay a permission request (e.g., plan approval) to the connected desktop
   * app via SSE and wait for a response via the `/command` endpoint.
   *
   * The promise waits indefinitely — if SSE is disconnected, the event is
   * buffered by broadcastEvent and replayed when the client reconnects. Session
   * cleanup force-resolves all pending permissions, so there is no leak.
   */
  private async relayPermissionToClient(
    params: RelayedPermissionRequest,
  ): Promise<RelayedPermissionResponse> {
    return (await this.awaitPermissionAnswer(params)).response;
  }

  private awaitPermissionAnswer(
    params: RelayedPermissionRequest,
  ): Promise<PermissionAnswer> {
    const requestId = crypto.randomUUID();
    const toolCallId = params.toolCall?.toolCallId as string | undefined;
    const fullRequest = {
      type: "permission_request",
      requestId,
      options: params.options,
      toolCall: params.toolCall,
    };
    const rejectOnlyRequest =
      this.eventStreamSender?.rejectOnlyIfOversized(fullRequest) ?? null;
    const request = rejectOnlyRequest ?? fullRequest;
    const options = request.options as typeof params.options;

    this.broadcastEvent(request);

    // Persist the request so a client that connects after the live event can
    // recover the requestId from the log and re-surface the prompt.
    this.persistPermissionLifecycle(POSTHOG_NOTIFICATIONS.PERMISSION_REQUEST, {
      requestId,
      toolCallId,
      options,
      toolCall: request.toolCall,
    });

    const toolCallMeta = params.toolCall?._meta as
      | { codeToolKind?: unknown }
      | undefined;
    return new Promise((resolve) => {
      this.pendingPermissions.set(requestId, {
        resolve,
        toolCallId,
        optionIds: new Set(options.map((option) => option.optionId)),
        validateOptionIds:
          rejectOnlyRequest !== null ||
          toolCallMeta?.codeToolKind !== "question",
      });
    });
  }

  private persistPermissionLifecycle(
    method: string,
    params: Record<string, unknown>,
  ): void {
    if (!this.session) return;
    // appendRawLine wraps the line in the {type, timestamp, notification}
    // envelope, so pass the bare notification (matching broadcastTurnComplete).
    this.session.logWriter.appendRawLine(
      this.session.payload.run_id,
      JSON.stringify({ jsonrpc: "2.0", method, params }),
    );
  }

  private resolvePermission(
    requestId: string,
    optionId: string,
    customInput?: string,
    answers?: Record<string, string>,
    answerer: Omit<PermissionAnswer, "response"> = {},
  ): "resolved" | "not_found" | "invalid_option" {
    const pending = this.pendingPermissions.get(requestId);
    if (!pending) return "not_found";
    // The request stays parked and resolvable — a corrected response with an
    // offered option can still settle it.
    if (pending.validateOptionIds && !pending.optionIds.has(optionId)) {
      return "invalid_option";
    }

    this.pendingPermissions.delete(requestId);

    this.persistPermissionLifecycle(POSTHOG_NOTIFICATIONS.PERMISSION_RESOLVED, {
      requestId,
      toolCallId: pending.toolCallId,
      optionId,
    });

    const meta: Record<string, unknown> = {};
    if (customInput) meta.customInput = customInput;
    if (answers) meta.answers = answers;

    pending.resolve({
      response: {
        outcome: { outcome: "selected" as const, optionId },
        ...(Object.keys(meta).length > 0 ? { _meta: meta } : {}),
      },
      ...answerer,
    });
    return "resolved";
  }
}
