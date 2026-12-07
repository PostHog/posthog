import type { BeforeSendFn } from 'posthog-js'

const NETWORK_PLUGIN = 'rrweb/network@1'
const REDACTED = 'redacted'
const REDACTED_BODY = '[SessionRecording] body redacted as might contain a destination secret'
// The path of a Slack, Teams, Discord or generic webhook URL is the credential, and a PagerDuty routing key
// lets anyone open incidents. The SDK body scrubbing only matches words like "token" and "secret", so it misses both.
const SECRET_FIELD = /webhook[_-]?url|routing[_-]?key/i
// The create and roll responses of personal and service account API keys return the raw key in a field named
// `value`, next to field names and scopes that the SDK body scrubbing does not match.
const API_KEY_PREFIX = 'phx_'
// Only the webhook destination templates define a `url` input, so `inputs.url` of a destination is its webhook URL.
const MAY_HOLD_SECRET = /webhook[_-]?url|routing[_-]?key|"inputs"|"value":\s*"phx_/i
// Person and messaging endpoints return addresses, names and message content, and their queries carry what was searched.
const PERSONAL_DATA_PATH =
    /\/api\/(?:projects|environments)\/\d+\/(?:persons|transactional_email_log|workflow_email_log|messaging_preferences|messaging_suppressions|hog_flows\/(?:messaging_overview|send_calendar|reputation|[0-9a-f-]+))(?:[/?#]|$)/i
const PERSONAL_DATA_REDACTED_BODY = '[SessionRecording] body redacted as it holds personal data'

function redactArray(value: unknown[]): unknown[] {
    const redacted = value.map(redactSecretFields)
    return redacted.some((item, index) => item !== value[index]) ? redacted : value
}

function redactUrlInput(inputs: unknown): unknown {
    if (!inputs || typeof inputs !== 'object' || Array.isArray(inputs)) {
        return inputs
    }
    const { url } = inputs as Record<string, unknown>
    return url === undefined || url === null ? inputs : { ...inputs, url: REDACTED }
}

function redactField(key: string, item: unknown): unknown {
    if (SECRET_FIELD.test(key) && item !== null && item !== '') {
        return REDACTED
    }
    if (key === 'value' && typeof item === 'string' && item.startsWith(API_KEY_PREFIX)) {
        return REDACTED
    }
    const redacted = redactSecretFields(item)
    return key === 'inputs' ? redactUrlInput(redacted) : redacted
}

function redactObject(value: Record<string, unknown>): Record<string, unknown> {
    const entries = Object.entries(value).map(([key, item]) => [key, redactField(key, item)] as const)
    return entries.some(([key, item]) => item !== value[key]) ? Object.fromEntries(entries) : value
}

function redactSecretFields(value: unknown): unknown {
    if (!value || typeof value !== 'object') {
        return value
    }
    return Array.isArray(value) ? redactArray(value) : redactObject(value as Record<string, unknown>)
}

export function redactDestinationSecrets(body: unknown): unknown {
    if (typeof body !== 'string' || !MAY_HOLD_SECRET.test(body)) {
        return body
    }
    // A deeply nested body overflows the stack during traversal. The SDK drops the whole $snapshot event
    // when a before_send function throws, so every failure here redacts the body instead.
    try {
        const parsed = JSON.parse(body)
        const redacted = redactSecretFields(parsed)
        return redacted === parsed ? body : JSON.stringify(redacted)
    } catch {
        return REDACTED_BODY
    }
}

function redactPersonalDataName(name: string): string {
    try {
        const url = new URL(name, 'http://relative.invalid')
        url.search = ''
        url.hash = ''
        const stripped = url.origin === 'http://relative.invalid' ? url.pathname : url.toString()
        return stripped === name ? name : stripped
    } catch {
        return name.split(/[?#]/)[0]
    }
}

// A Link header carries pagination URLs, and their query strings repeat what was searched.
function withoutLinkHeader(headers: unknown): unknown {
    if (!headers || typeof headers !== 'object' || Array.isArray(headers)) {
        return headers
    }
    const entries = Object.entries(headers)
    const kept = entries.filter(([key]) => key.toLowerCase() !== 'link')
    return kept.length === entries.length ? headers : Object.fromEntries(kept)
}

function redactPersonalDataRequest(request: Record<string, unknown>): Record<string, unknown> {
    const redactBody = (body: unknown): unknown =>
        body === undefined || body === null || body === '' ? body : PERSONAL_DATA_REDACTED_BODY
    const { name, requestBody, responseBody, responseHeaders } = request
    const redacted: Record<string, unknown> = {
        name: typeof name === 'string' ? redactPersonalDataName(name) : name,
        requestBody: redactBody(requestBody),
        responseBody: redactBody(responseBody),
    }
    if (responseHeaders !== undefined) {
        redacted.responseHeaders = withoutLinkHeader(responseHeaders)
    }
    return Object.entries(redacted).every(([key, value]) => value === request[key])
        ? request
        : { ...request, ...redacted }
}

function redactRequest(request: unknown): unknown {
    if (!request || typeof request !== 'object') {
        return request
    }
    const { name, requestBody, responseBody } = request as Record<string, unknown>
    if (typeof name === 'string' && PERSONAL_DATA_PATH.test(name)) {
        return redactPersonalDataRequest(request as Record<string, unknown>)
    }
    const redactedRequestBody = redactDestinationSecrets(requestBody)
    const redactedResponseBody = redactDestinationSecrets(responseBody)
    if (redactedRequestBody === requestBody && redactedResponseBody === responseBody) {
        return request
    }
    return { ...request, requestBody: redactedRequestBody, responseBody: redactedResponseBody }
}

function redactSnapshots(snapshots: unknown): unknown {
    if (!Array.isArray(snapshots)) {
        return snapshots
    }
    let copy: unknown[] | null = null
    snapshots.forEach((snapshot, index) => {
        const data = snapshot?.data
        const requests = data?.plugin === NETWORK_PLUGIN ? data.payload?.requests : undefined
        if (!Array.isArray(requests)) {
            return
        }
        const redacted = requests.map(redactRequest)
        if (redacted.every((request, i) => request === requests[i])) {
            return
        }
        copy ??= [...snapshots]
        copy[index] = { ...snapshot, data: { ...data, payload: { ...data.payload, requests: redacted } } }
    })
    return copy ?? snapshots
}

// A maskCapturedNetworkRequestFn would replace the SDK's body scrubbing, so this runs in before_send after it.
export const redactDestinationSecretsInReplay: BeforeSendFn = (event) => {
    const snapshots = event?.properties?.$snapshot_data
    const redacted = redactSnapshots(snapshots)
    return redacted === snapshots
        ? event
        : event && { ...event, properties: { ...event.properties, $snapshot_data: redacted } }
}
