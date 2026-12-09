/**
 * Actionable recovery hints appended to tool errors that a plain retry will not fix (409, 5xx).
 *
 * `handleToolError` returns the raw PostHog API error verbatim. For a 5xx that
 * body is usually an opaque "Internal Server Error" that gives an agent nothing
 * to act on — it just retries the same failing call. These hints add a short,
 * endpoint-aware "here's how to recover" footer, modeled on the multi-line
 * guidance that `MissingProjectContextError` and `formatPermissionErrorMessage`
 * already give for their cases (name the next tools to call, in order).
 *
 * Matching is keyed off the failed request URL — the source of truth for what
 * actually broke — so it works in both the direct MCP tool path and the `exec`
 * path without depending on how the tool name is plumbed through.
 */

/**
 * The logs query endpoints scan ClickHouse and time out (surfacing as a 5xx)
 * when the window is too wide or the filters too loose. They all share the same
 * narrow-and-retry recovery: shrink the window, add a service/attribute filter,
 * and pre-size with the cheap count tools before pulling rows.
 */
const LOGS_QUERY_RECOVERY_HINT = [
    'This logs query failed server-side. The most common cause is a query that scans too much data and times out — not a bug in your filters.',
    '',
    'Narrow the query and retry:',
    '1. Shorten `dateRange` (e.g. `-1h` instead of `-1d`).',
    '2. Add `serviceNames` — discover them with `logs-attribute-values-list { key: "service.name", attribute_type: "resource" }` (or `logs-services`) — or add a `log_resource_attribute` filter to `filterGroup`.',
    '3. Size the volume first with `logs-count`, then locate the busy window with `logs-count-ranges` (each returned bucket carries a `date_from`/`date_to` you can feed back as the next `dateRange`), and only then call `query-logs`.',
    '',
    'Many cheap count calls beat one broad `query-logs`.',
].join('\n')

/** URL path fragments for the logs endpoints that share the recovery above. */
const LOGS_QUERY_URL_FRAGMENTS = [
    '/logs/query/',
    '/logs/count/',
    '/logs/count-ranges/',
    '/logs/services/',
    '/logs/sparkline/',
    '/logs/group-by/',
    '/logs/context/',
    '/logs/environments/',
]

const TRACING_QUERY_RECOVERY_HINT = [
    'This tracing query failed server-side. The most common cause is a query that scans too much data and times out — not a bug in your filters.',
    '',
    'Narrow the query and retry:',
    '1. Shorten `dateRange` (e.g. `-1h` instead of `-1d`).',
    '2. Add `serviceNames` — discover them with `apm-services-list` — or add a filter to `filterGroup`.',
    '3. Start from `apm-service-health` for per-service rates and latency, then drill into one service with `apm-spans-aggregate` before you pull spans with `query-apm-spans`.',
].join('\n')

const TRACING_QUERY_URL_FRAGMENT = '/tracing/spans/'

/**
 * The survey create/update endpoint returns a 5xx when a structured parameter
 * arrives as a JSON-encoded string instead of an object or array. Some MCP
 * clients stringify args whose generated schema is empty. The server then reads
 * a member of the string and fails. The recovery is to send the parameter as a
 * real JSON value.
 */
const SURVEY_WRITE_RECOVERY_HINT = [
    'This survey write failed server-side. The most common cause is a structured parameter sent as a JSON-encoded string instead of a real object or array — not a bug in the survey itself.',
    '',
    'Check `targeting_flag_filters`, `conditions`, `appearance`, `questions`, and `form_content`. Each must be a JSON object or array, not a string.',
    '',
    'Wrong: `targeting_flag_filters: "{\\"groups\\": []}"`.',
    'Right: `targeting_flag_filters: { "groups": [] }`.',
    '',
    'Fix the value that is a string, then retry once.',
].join('\n')

/**
 * Matches the survey create and update paths (`/surveys/` and `/surveys/{id}/`)
 * but not the sub-action paths (`/surveys/{id}/stats/`, `/launch/`, `/stop/`),
 * whose 5xx failures are query problems, not input problems.
 */
const SURVEY_WRITE_URL_RE = /\/surveys\/(?:[^/]+\/)?$/

const CONFLICT_RECOVERY_HINT = [
    'This request conflicts with the current state in PostHog, so sending it again unchanged will fail the same way.',
    '',
    'Use the reason and any state fields in the detail below, or fetch the resource again to see its current state. Then change the request to fit that state, or stop and tell the user.',
].join('\n')

interface RecoveryHintInput {
    /** The failed request URL (from `PostHogApiError.url`), if the error was an HTTP failure. */
    url?: string | undefined
    /** The HTTP status code, if known. */
    status?: number | undefined
    retryAfterSeconds?: number | null
}

/**
 * Returns an actionable recovery hint for a failed tool call, or `undefined`
 * when none applies.
 *
 * Fires for conflicts (409), server-side failures (5xx), and non-HTTP errors
 * with no status. Other 4xx responses already carry an actionable validation
 * detail and must not be buried under a generic hint.
 */
export function getToolRecoveryHint({ url, status, retryAfterSeconds }: RecoveryHintInput): string | undefined {
    if (status === 503 && retryAfterSeconds != null) {
        return `The PostHog API is temporarily unavailable. Wait at least ${retryAfterSeconds} seconds before retrying this request.`
    }

    if (status === 409) {
        return CONFLICT_RECOVERY_HINT
    }

    // Other 4xx responses are recoverable agent input, already surfaced verbatim upstream.
    if (status !== undefined && status < 500) {
        return undefined
    }
    if (url && LOGS_QUERY_URL_FRAGMENTS.some((fragment) => url.includes(fragment))) {
        return LOGS_QUERY_RECOVERY_HINT
    }
    if (url && url.includes(TRACING_QUERY_URL_FRAGMENT)) {
        return TRACING_QUERY_RECOVERY_HINT
    }
    if (url && SURVEY_WRITE_URL_RE.test(url)) {
        return SURVEY_WRITE_RECOVERY_HINT
    }
    return undefined
}
