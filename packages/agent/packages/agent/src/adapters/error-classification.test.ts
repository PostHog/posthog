import { describe, expect, it } from "vitest";
import {
  agentErrorRetryAfterMs,
  classifyAgentError,
  isPromptTooLongError,
  isRetryableUpstreamErrorClassification,
  sanitizeAgentErrorCause,
} from "./error-classification";

describe("classifyAgentError", () => {
  it.each([
    ["API Error: terminated", "upstream_stream_terminated"],
    [
      "API Error: Connection closed mid-response. The response above may be incomplete.",
      "upstream_stream_terminated",
    ],
    [
      "API Error: The socket connection was closed unexpectedly.",
      "upstream_stream_terminated",
    ],
    [
      "The socket connection was closed unexpectedly. For more information, pass `verbose: true`",
      "upstream_stream_terminated",
    ],
    ["socket connection closed", "upstream_stream_terminated"],
    ["API Error: Connection error.", "upstream_connection_error"],
    ["ACP connection closed", "upstream_connection_error"],
    ["API Error: Request timed out.", "upstream_timeout"],
    [
      "API Error: 429 Rate limit exceeded: This agent run reached its spend limit. Try again in about 24 hours.",
      "task_spend_limit",
    ],
    ["API Error: 429 rate limited", "upstream_rate_limited"],
    [
      "rate limit exceeded: Rate limit reached for test-model",
      "upstream_rate_limited",
    ],
    ["Rate limit reached for test-model", "upstream_rate_limited"],
    ['{"error":{"code":"rate_limit_exceeded"}}', "upstream_rate_limited"],
    ["The model is at capacity. Try again later.", "upstream_rate_limited"],
    ["API Error: 529 overloaded", "upstream_provider_failure"],
    ["API Error: Content block not found", "content_block_rejection"],
    [
      "API Error: Content block is not a thinking block",
      "content_block_rejection",
    ],
    // The codex app-server reports provider HTTP failures with its own wording.
    [
      "unexpected status 429 Too Many Requests: slow down",
      "upstream_rate_limited",
    ],
    [
      "unexpected status 502 Bad Gateway: upstream unavailable",
      "upstream_provider_failure",
    ],
    ["unexpected status 403 Forbidden: needs a paid plan", "agent_error"],
    [
      "exceeded retry limit, last status: 429 Too Many Requests, request id: req_123",
      "upstream_rate_limited",
    ],
    ["exceeded retry limit, last status: 401 Unauthorized", "agent_error"],
    ["Flex capacity unavailable.", "upstream_rate_limited"],
    ["Internal error: Flex capacity unavailable.", "upstream_rate_limited"],
    [
      "Selected model is at capacity. Please try a different model.",
      "upstream_rate_limited",
    ],
    [
      "[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=null",
      "turn_ended_without_response",
    ],
    [
      "[ede_diagnostic] result_type=assistant last_content_type=text stop_reason=null",
      "agent_error",
    ],
    [
      "Claude AI usage limit reached. Your limit will reset at 3pm.",
      "subscription_usage_limit",
    ],
    ["API Error: 402", "gateway_usage_limit"],
    [
      'API Error: 402 {"type":"error","error":{"type":"billing_error","message":"admission rejected"}}',
      "gateway_usage_limit",
    ],
    [
      "unexpected status 402 Payment Required: attribution budget exceeded: example-scope",
      "gateway_usage_limit",
    ],
    [
      'API Error: 402 {"error":{"code":"credit_bucket_exhausted","message":"Example org reached its usage limit"}}',
      "subscription_usage_limit",
    ],
    [
      "API Error: 402 Rate limit exceeded: example cap",
      "upstream_rate_limited",
    ],
    ["API Error: 4020 example body quotes API Error: 402", "agent_error"],
    [
      "API Error: 400 the example body quotes API Error: 402",
      "upstream_request_rejected",
    ],
    ["API Error: 400 invalid request", "upstream_request_rejected"],
    [
      '{"error":{"message":"router rejected request","type":"invalid_request_error","param":null,"code":"bad_request"}}',
      "upstream_request_rejected",
    ],
    [
      "unexpected status 422 Unprocessable Entity: unsupported parameter",
      "upstream_request_rejected",
    ],
    [
      "Stream error: this example prompt was flagged for potentially high-risk cyber activity.",
      "upstream_request_rejected",
    ],
    [
      "unexpected status 503 Service Unavailable: echoed text was flagged for potentially high-risk cyber activity",
      "upstream_provider_failure",
    ],
    [
      "API Error: 429 echoed text was flagged for potentially high-risk cyber activity",
      "upstream_rate_limited",
    ],
    [
      "Stream error: a prompt saying rate limit exceeded was flagged for potentially high-risk cyber activity.",
      "upstream_request_rejected",
    ],
    [
      "Stream error: a prompt quoting API Error: 529 was flagged for potentially high-risk cyber activity.",
      "upstream_request_rejected",
    ],
    // 413 is a hard client rejection, never a transient upstream failure.
    ["API Error: 413 Payload Too Large", "agent_error"],
    [
      "Connection closed mid-response without the API Error prefix",
      "agent_error",
    ],
    ["some unrelated failure", "agent_error"],
    [undefined, "agent_error"],
  ] as const)("classifies %j as %s", (message, expected) => {
    expect(classifyAgentError(message)).toBe(expected);
  });
});

describe("isRetryableUpstreamErrorClassification", () => {
  it.each([
    ["upstream_stream_terminated", true],
    ["upstream_connection_error", true],
    ["upstream_timeout", true],
    ["upstream_provider_failure", true],
    ["upstream_rate_limited", true],
    ["task_spend_limit", false],
    ["content_block_rejection", false],
    ["turn_ended_without_response", false],
    ["subscription_usage_limit", false],
    ["gateway_usage_limit", false],
    ["upstream_request_rejected", false],
    ["agent_error", false],
  ] as const)("marks %s as retryable: %s", (classification, expected) => {
    expect(isRetryableUpstreamErrorClassification(classification)).toBe(
      expected,
    );
  });
});

describe("sanitizeAgentErrorCause", () => {
  it.each([
    [
      "Rate limit reached for a private model",
      "upstream_rate_limited",
      "upstream_rate_limited",
    ],
    [
      "API Error: 429 private provider body",
      "upstream_rate_limited",
      "upstream_rate_limited",
    ],
    [
      "unexpected status 429 private provider body",
      "upstream_rate_limited",
      "upstream_rate_limited",
    ],
    [
      "unexpected status 503 Service Unavailable: private provider body",
      "upstream_provider_failure",
      "unexpected status 503",
    ],
    [
      "unexpected status 403 Forbidden: private provider body",
      "agent_error",
      "unexpected status 403",
    ],
    [
      "API Error: 529 private provider body",
      "upstream_provider_failure",
      "API Error: 529",
    ],
    [
      "Internal error: API Error: 403 private provider body",
      "agent_error",
      "API Error: 403",
    ],
    [
      "provider request failed without a status",
      "upstream_provider_failure",
      "upstream_provider_failure",
    ],
    [
      "Connection failed: private request details",
      "upstream_connection_error",
      "upstream_connection_error",
    ],
    [
      "Stream terminated after private tool output",
      "upstream_stream_terminated",
      "upstream_stream_terminated",
    ],
    [
      "Request timed out after sending private repository content",
      "upstream_timeout",
      "upstream_timeout",
    ],
    [
      '{"error":{"message":"router rejected request","type":"invalid_request_error","param":null,"code":"bad_request"}}',
      "upstream_request_rejected",
      "router rejected request",
    ],
    [
      '{"error":{"message":"model \\"gpt-x\\" is not allowed","type":"invalid_request_error"}}',
      "upstream_request_rejected",
      'model "gpt-x" is not allowed',
    ],
    [
      `{"error":{"message":"${"x".repeat(250)}","type":"invalid_request_error"}}`,
      "upstream_request_rejected",
      "x".repeat(200),
    ],
    [
      "Stream error: a prompt with private details was flagged for potentially high-risk cyber activity.",
      "upstream_request_rejected",
      "Request flagged for potentially high-risk cyber activity",
    ],
    [
      '{"error":{"message":"private prompt text was flagged for potentially high-risk cyber activity"}}',
      "upstream_request_rejected",
      "Request flagged for potentially high-risk cyber activity",
    ],
    ["agent process exited", "agent_error", "agent process exited"],
  ] as const)("sanitizes %j as %j", (message, classification, expected) => {
    expect(sanitizeAgentErrorCause(message, classification)).toBe(expected);
  });

  it("keeps a rejected request cause when sanitized again", () => {
    const once = sanitizeAgentErrorCause(
      '{"error":{"message":"router rejected request","type":"invalid_request_error","param":null,"code":"bad_request"}}',
      "upstream_request_rejected",
    );

    expect(sanitizeAgentErrorCause(once, "upstream_request_rejected")).toBe(
      once,
    );
  });

  it("limits an unclassified cause before persistence", () => {
    const cause = "private response content ".repeat(100);

    expect(sanitizeAgentErrorCause(cause, "agent_error")).toHaveLength(400);
  });
});

describe("agentErrorRetryAfterMs", () => {
  it.each([
    ["Please try again in 12.3s.", 12_300],
    ["Try again in 1.5 seconds.", 1_500],
    ["Please TRY AGAIN IN 28ms.", 28],
    ["try again in 1.5 milliseconds", 2],
    ["try again in 0s", 0],
    ["try again in -2s", undefined],
    ["try again in 12 bananas", undefined],
    ["try again in 999999999999999999s", undefined],
    ["Rate limit exceeded", undefined],
  ])("parses %j as %j milliseconds", (message, expected) => {
    expect(agentErrorRetryAfterMs(message as string)).toBe(expected);
  });
});

describe("isPromptTooLongError", () => {
  it.each([
    [
      'API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 214431 tokens > 204698 maximum"}}',
      true,
    ],
    [
      'API Error: 413 {"error":{"message":"litellm.ContextWindowExceededError: The estimated number of input and maximum output tokens (262334) exceeded this model context window limit (262144)","code":"5021"}}',
      true,
    ],
    // Must match without the "API Error: 413" prefix.
    [
      "litellm.ContextWindowExceededError: The estimated number of input and maximum output tokens (262334) exceeded this model context window limit (262144)",
      true,
    ],
    // The ACP-wrapped shape the agent-server catch actually sees.
    [
      'Internal error: API Error: 413 {"error":{"message":"exceeded this model context window limit (262144)"}}',
      true,
    ],
    // Any gateway 413 means an oversized payload, whatever the body text.
    ["API Error: 413 Payload Too Large", true],
    // Pins the 413 matcher's i flag.
    ["api error: 413 payload too large", true],
    ["API Error: 429 rate limited", false],
    ["API Error: 400 invalid request", false],
    ["some unrelated failure", false],
  ] as const)("detects %j as %s", (message, expected) => {
    expect(isPromptTooLongError(new Error(message))).toBe(expected);
  });

  it("handles non-Error inputs", () => {
    expect(isPromptTooLongError({ message: "prompt is too long" })).toBe(true);
    expect(isPromptTooLongError(undefined)).toBe(false);
  });
});
