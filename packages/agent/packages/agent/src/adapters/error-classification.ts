import {
  getErrorMessage,
  isUpstreamRequestRejected,
} from "@posthog/agent-contracts";

export type AgentErrorClassification =
  | "upstream_stream_terminated"
  | "upstream_connection_error"
  | "upstream_timeout"
  | "upstream_provider_failure"
  | "upstream_rate_limited"
  | "content_block_rejection"
  | "turn_ended_without_response"
  | "subscription_usage_limit"
  | "task_spend_limit"
  | "gateway_usage_limit"
  | "upstream_request_rejected"
  | "agent_error";

const RETRYABLE_UPSTREAM_ERROR_CLASSIFICATIONS =
  new Set<AgentErrorClassification>([
    "upstream_stream_terminated",
    "upstream_connection_error",
    "upstream_timeout",
    "upstream_provider_failure",
    "upstream_rate_limited",
  ]);

export function isRetryableUpstreamErrorClassification(
  classification: AgentErrorClassification,
): boolean {
  return RETRYABLE_UPSTREAM_ERROR_CLASSIFICATIONS.has(classification);
}

const UPSTREAM_PROVIDER_ERROR_STATUS_PATTERN = /API Error:\s*5\d\d\b/i;
// The codex app-server reports a provider HTTP failure as
// "unexpected status <code> <reason>: <body>" instead of the "API Error:" wording.
const CODEX_PROVIDER_ERROR_STATUS_PATTERN = /unexpected status\s*5\d\d\b/i;
// OpenAI refuses a flex-tier request when it has no flex capacity. The
// refusal carries no HTTP status in the text, but it is transient.
const UPSTREAM_CAPACITY_UNAVAILABLE_PATTERN = /\bcapacity unavailable\b/i;
const UPSTREAM_RATE_LIMIT_PATTERN =
  /\brate limit (?:exceeded|reached)\b|\brate_limit_exceeded\b|\bmodel is at capacity\b|\b(?:API Error:|unexpected status|exceeded retry limit, last status:)\s*429\b/i;
const CODEX_SERVER_OVERLOADED_PATTERN = /\bSelected model is at capacity\b/i;
const SANDBOX_TASK_SPEND_LIMIT_PATTERN =
  /This agent run reached its spend limit/i;
const TURN_ENDED_WITHOUT_RESPONSE_PATTERN =
  /\[ede_diagnostic\]\s+result_type=user\b/i;
// Anthropic's exact CLI wording for a Claude Pro/Max own-subscription limit
// isn't pinned anywhere we can check offline, so this matches the phrase
// loosely rather than a fixed string. Update this if the real wording turns
// out to differ.
const SUBSCRIPTION_USAGE_LIMIT_PATTERN = /usage limit/i;
const LEADING_STATUS_PATTERN = /\b(?:API Error:|unexpected status)\s*(\d+)/i;
const PROVIDER_SAFETY_REFUSAL_PATTERN =
  /flagged for potentially high-risk cyber activity/i;
const PROVIDER_SAFETY_REFUSAL_CAUSE =
  "Request flagged for potentially high-risk cyber activity";
// Only a status that opens the error is the transport's own; later ones can be echoed prompt text.
const LEADING_RETRYABLE_STATUS_PATTERN =
  /^(?:API Error:|unexpected status|exceeded retry limit, last status:)\s*(?:429|5\d\d)\b/i;

/**
 * Classify error strings surfaced by agent adapters. Transient upstream
 * failures are retriable when they match exact stream/connection patterns or
 * retryable provider HTTP statuses; most other errors are not.
 */
export function classifyAgentError(
  result: string | undefined,
): AgentErrorClassification {
  if (!result) return "agent_error";
  const text = result.trim();
  // Anthropic SDK surfaces an undici fetch abort as "API Error: terminated".
  if (/API Error:\s*terminated\b/i.test(text)) {
    return "upstream_stream_terminated";
  }
  // Claude Code surfaces an SSE stream that dies after content started
  // (no message_stop) as "Connection closed mid-response". Seen when a
  // gateway pod is replaced mid-stream or an intermediary cuts the socket
  // during a long silent stretch.
  if (/API Error:.*Connection closed mid-response/i.test(text)) {
    return "upstream_stream_terminated";
  }
  // Transport-level socket deaths reported by fetch implementations
  // (Bun/undici wording varies) — same failure mode as above. These are raw
  // transport errors, so they don't always carry the "API Error:" prefix.
  if (/socket connection (?:was )?closed/i.test(text)) {
    return "upstream_stream_terminated";
  }
  if (/API Error:\s*Connection error\b/i.test(text)) {
    return "upstream_connection_error";
  }
  // An idle cloud sandbox can be reclaimed between turns. A later follow-up
  // reaches the old ACP transport before the host resumes a replacement run.
  if (/^ACP connection closed$/i.test(text)) {
    return "upstream_connection_error";
  }
  if (/API Error:.*\b(?:timed out|timeout)\b/i.test(text)) {
    return "upstream_timeout";
  }
  if (SANDBOX_TASK_SPEND_LIMIT_PATTERN.test(text)) {
    return "task_spend_limit";
  }
  if (
    PROVIDER_SAFETY_REFUSAL_PATTERN.test(text) &&
    !LEADING_RETRYABLE_STATUS_PATTERN.test(text)
  ) {
    return "upstream_request_rejected";
  }
  if (
    UPSTREAM_RATE_LIMIT_PATTERN.test(text) ||
    CODEX_SERVER_OVERLOADED_PATTERN.test(text) ||
    UPSTREAM_CAPACITY_UNAVAILABLE_PATTERN.test(text)
  ) {
    return "upstream_rate_limited";
  }
  if (
    UPSTREAM_PROVIDER_ERROR_STATUS_PATTERN.test(text) ||
    CODEX_PROVIDER_ERROR_STATUS_PATTERN.test(text)
  ) {
    return "upstream_provider_failure";
  }
  if (/API Error:\s*Content block\b/i.test(text)) {
    return "content_block_rejection";
  }
  if (TURN_ENDED_WITHOUT_RESPONSE_PATTERN.test(text)) {
    return "turn_ended_without_response";
  }
  if (SUBSCRIPTION_USAGE_LIMIT_PATTERN.test(text)) {
    return "subscription_usage_limit";
  }
  if (text.match(LEADING_STATUS_PATTERN)?.[1] === "402") {
    return "gateway_usage_limit";
  }
  if (isUpstreamRequestRejected(text)) {
    return "upstream_request_rejected";
  }
  return "agent_error";
}

export function sanitizeAgentErrorCause(
  result: string,
  classification: AgentErrorClassification,
): string {
  if (classification === "upstream_rate_limited") return classification;
  const text = result.trim();
  const codexStatus = text.match(/\bunexpected status\s+(\d{3})\b/i);
  if (codexStatus) {
    return `unexpected status ${codexStatus[1]}`;
  }
  const apiStatus = text.match(/\bAPI Error:\s*(\d{3})\b/i);
  if (apiStatus) {
    return `API Error: ${apiStatus[1]}`;
  }
  if (
    classification === "upstream_provider_failure" ||
    classification === "upstream_connection_error" ||
    classification === "upstream_stream_terminated" ||
    classification === "upstream_timeout"
  ) {
    return classification;
  }
  if (classification === "upstream_request_rejected") {
    const safetyRefusalCause = providerSafetyRefusalCause(text);
    if (safetyRefusalCause) {
      return safetyRefusalCause;
    }
    if (!text.startsWith("{")) {
      return text.slice(0, 200);
    }
    return (rejectedRequestMessage(text) ?? classification).slice(0, 200);
  }
  return text.slice(0, 400);
}

export function providerSafetyRefusalCause(text: string): string | undefined {
  return PROVIDER_SAFETY_REFUSAL_PATTERN.test(text)
    ? PROVIDER_SAFETY_REFUSAL_CAUSE
    : undefined;
}

export function agentErrorRetryAfterMs(result: string): number | undefined {
  const match = result.match(
    /\btry again in\s+(\d+(?:\.\d+)?)\s*(milliseconds?|ms|seconds?|s)\b/i,
  );
  if (!match) return undefined;
  const delayMs = Number(match[1]) * (/^m/i.test(match[2]) ? 1 : 1_000);
  // Node timers overflow to a one-millisecond delay above this limit.
  return Number.isFinite(delayMs) && delayMs <= 2_147_483_647
    ? Math.ceil(delayMs)
    : undefined;
}

export function rejectedRequestMessage(body: string): string | undefined {
  try {
    const message = JSON.parse(body)?.error?.message;
    return typeof message === "string" ? message : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Hard API rejection: the prompt exceeds the model's context window
 * (Anthropic phrasing, or the LLM gateway's HTTP 413). Retrying the same
 * transcript can never succeed; callers must shrink the prompt.
 */
export function isPromptTooLongError(error: unknown): boolean {
  const message = getErrorMessage(error);
  return (
    /prompt is too long/i.test(message) ||
    /exceeded this model context window limit/i.test(message) ||
    /API Error:\s*413\b/i.test(message)
  );
}
