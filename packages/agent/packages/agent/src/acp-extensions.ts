/**
 * PostHog-specific ACP extensions.
 *
 * These follow the ACP extensibility model:
 * - Custom notification methods are prefixed with `_posthog/`
 * - Custom data can be attached via `_meta` fields
 *
 * See: https://agentclientprotocol.com/docs/extensibility
 */

/**
 * Custom notification methods for PostHog-specific events.
 * Used with AgentSideConnection.extNotification() or Client.extNotification()
 */
export const POSTHOG_NOTIFICATIONS = {
  /** Git branch was created for a task */
  BRANCH_CREATED: "_posthog/branch_created",

  /** Task run has started execution */
  RUN_STARTED: "_posthog/run_started",

  COMMAND_DISPATCHED: "_posthog/agent_command_dispatched",

  /** Task has completed (success or failure) */
  TASK_COMPLETE: "_posthog/task_complete",

  /** Agent finished processing a turn (prompt returned, waiting for next input) */
  TURN_COMPLETE: "_posthog/turn_complete",

  /** Background/task-notification-triggered reply finished. Same rendering
   * effect as TURN_COMPLETE (closes out the current turn) without touching
   * the tracked prompt lifecycle that TURN_COMPLETE drives on the agent side. */
  BACKGROUND_TURN_COMPLETE: "_posthog/background_turn_complete",

  /** Background/task-notification-triggered reply started without a prompt RPC. */
  BACKGROUND_TURN_STARTED: "_posthog/background_turn_started",

  /** Error occurred during task execution */
  ERROR: "_posthog/error",

  /** Agent runtime failed before its session became ready */
  INITIALIZATION_FAILED: "_posthog/initialization_failed",

  /** Console/log output from the agent */
  CONSOLE: "_posthog/console",

  /** Maps taskRunId to agent's sessionId and adapter type (for resumption) */
  SDK_SESSION: "_posthog/sdk_session",

  /** Agent mode changed (interactive/background) */
  MODE_CHANGE: "_posthog/mode_change",

  /** Request to resume a session from previous state */
  SESSION_RESUME: "_posthog/session/resume",

  /** User message sent from client to agent */
  USER_MESSAGE: "_posthog/user_message",

  /** Request to cancel current operation */
  CANCEL: "_posthog/cancel",

  /** Request to close the session */
  CLOSE: "_posthog/close",

  /** Agent status update (thinking, working, etc.) */
  STATUS: "_posthog/status",

  /** Structured backend progress notification; events in the same turn group into one card on the client */
  PROGRESS: "_posthog/progress",

  /** Task-level notification (progress, milestones) */
  TASK_NOTIFICATION: "_posthog/task_notification",

  /** Marks a boundary for log compaction */
  COMPACT_BOUNDARY: "_posthog/compact_boundary",

  /** Conversation history was cleared via /clear. Carries the fresh SDK
   * session id; rehydration treats the entry as a conversation boundary. */
  CONVERSATION_CLEARED: "_posthog/conversation_cleared",

  /** Token usage update for a session turn */
  USAGE_UPDATE: "_posthog/usage_update",

  /** PostHog products used during a turn (derived from MCP exec calls) */
  RESOURCES_USED: "_posthog/resources_used",

  MEMORY_READ: "_posthog/memory_read",

  /** Response to a relayed permission request (plan approval, question) */
  PERMISSION_RESPONSE: "_posthog/permission_response",

  /** Permission request raised by the agent, persisted to the log so a reconnecting client can recover its requestId */
  PERMISSION_REQUEST: "_posthog/permission_request",

  /** Permission request resolved, persisted so a reconnecting client can tell it is no longer pending */
  PERMISSION_RESOLVED: "_posthog/permission_resolved",

  /** RTK output-compression token savings tallied at the end of a run */
  RTK_SAVINGS: "_posthog/rtk_savings",

  BUDGET_STEER: "_posthog/budget_steer",

  /** Latest native Codex goal state, persisted so cold cloud resumes can restore it. */
  CODEX_GOAL: "_posthog/codex_goal",
  /** Desktop → sandbox reply to an MCP relay request (docs/CLOUD-MCP-RELAY.md). */
  MCP_RESPONSE: "_posthog/mcp_response",
  CREDENTIAL_REQUEST: "_posthog/credential_request",
  CREDENTIAL_RESPONSE: "_posthog/credential_response",
  PROCESS_KILLED: "_posthog/process_killed",
  EVENT_STREAM_LOSS: "_posthog/event_stream_loss",
  SESSION_LOG_GAP: "_posthog/session_log_gap",
} as const;

export type ProcessKilledParams = {
  pid: number;
  comm: string;
  treeRssBytes: number;
  memoryCurrentBytes: number;
  memoryLimitBytes: number;
  signal: string;
  at: string;
};

export type SteerDeclineCause =
  | "cancelled"
  | "compacting"
  | "continuation_failed"
  | "no_in_flight_turn"
  | "no_owner_turn"
  | "steer_in_flight"
  | "turn_ended_first"
  | "turn_failed"
  | "turn_not_steerable";

export function steerDeclined(cause: SteerDeclineCause): {
  stopReason: "end_turn";
  _meta: { steer: false; steerDeclineCause: SteerDeclineCause };
} {
  return {
    stopReason: "end_turn",
    _meta: { steer: false, steerDeclineCause: cause },
  };
}

export type NativeGoalState = {
  objective: string;
  status:
    | "active"
    | "paused"
    | "blocked"
    | "usageLimited"
    | "budgetLimited"
    | "complete";
};

/**
 * Custom request methods for PostHog-specific operations that need a response
 * (request/response, not fire-and-forget). Used with
 * ClientSideConnection.extMethod() on the sender and Agent.extMethod() on the
 * receiver.
 */
export const POSTHOG_METHODS = {
  /**
   * Client requests a session refresh between turns. Payload may include
   * `mcpServers` to trigger a resume-with-new-options reinit; future fields
   * can extend this without adding new methods. Returns once the refresh has
   * completed so the caller can safely send the next prompt.
   */
  REFRESH_SESSION: "_posthog/refresh_session",

  /**
   * One-shot side question ("/btw"): forks the live session's transcript into
   * a single-turn, tool-less query and returns `{ answer }` without touching
   * the main conversation. Payload: `{ question: string }`.
   */
  SIDE_QUESTION: "_posthog/side_question",
} as const;

type PosthogNotification =
  (typeof POSTHOG_NOTIFICATIONS)[keyof typeof POSTHOG_NOTIFICATIONS];

type PosthogMethod = (typeof POSTHOG_METHODS)[keyof typeof POSTHOG_METHODS];

/**
 * Does `method` match `expected`? Shared by notification and method matchers.
 * Handles the `__posthog/` double-prefix that extNotification() can produce.
 */
function matchesExt(method: string | undefined, expected: string): boolean {
  if (!method) return false;
  return method === expected || method === `_${expected}`;
}

/** Dispatcher check for incoming `extNotification` calls on the agent side. */
export function isNotification(
  method: string | undefined,
  expected: PosthogNotification,
): boolean {
  return matchesExt(method, expected);
}

/** Dispatcher check for incoming `extMethod` calls on the agent side. */
export function isMethod(
  method: string | undefined,
  expected: PosthogMethod,
): boolean {
  return matchesExt(method, expected);
}

/**
 * Names `traceId` on a turn-complete notification that reports none.
 *
 * The codex adapter mints this notification itself and reports no trace id, so
 * a rating on the turn has nothing to open. The gateway groups the run's
 * generations under the run id, which makes that id the turn's trace.
 */
export function withTurnTraceId(
  message: Record<string, unknown>,
  traceId: string | null | undefined,
): Record<string, unknown> {
  if (
    !traceId ||
    !isNotification(
      message.method as string | undefined,
      POSTHOG_NOTIFICATIONS.TURN_COMPLETE,
    )
  ) {
    return message;
  }
  const params = message.params;
  if (typeof params !== "object" || params === null) {
    return message;
  }
  if (typeof (params as { traceId?: unknown }).traceId === "string") {
    return message;
  }
  return { ...message, params: { ...params, traceId } };
}
