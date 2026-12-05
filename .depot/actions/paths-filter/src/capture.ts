import {randomUUID} from 'crypto'

const CAPTURE_URL = 'https://us.i.posthog.com/i/v1/analytics/events'
const SDK_INFO = 'posthog-paths-filter/1.0.0'

export interface CaptureEvent {
  event: string
  distinctId: string
  properties: Record<string, unknown>
}

// No retry, so telemetry never holds or fails the change-detection job.
export async function captureEvent(apiKey: string, event: CaptureEvent, timeoutMs: number): Promise<void> {
  const uuid = randomUUID()
  const now = new Date().toISOString()
  const response = await fetch(CAPTURE_URL, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${apiKey}`,
      'Content-Type': 'application/json',
      'User-Agent': SDK_INFO,
      'PostHog-Sdk-Info': SDK_INFO,
      'PostHog-Attempt': '1',
      'PostHog-Request-Id': randomUUID(),
      'PostHog-Request-Timestamp': now
    },
    body: JSON.stringify({
      created_at: now,
      batch: [{event: event.event, uuid, distinct_id: event.distinctId, timestamp: now, properties: event.properties}]
    }),
    signal: AbortSignal.timeout(timeoutMs)
  })
  if (!response.ok) {
    throw new Error(`capture ${response.status}`)
  }
  const rejected = await notStored(response, uuid)
  if (rejected) {
    throw new Error(`capture ${rejected}`)
  }
}

// Capture answers with one result per event, so a missing or unreadable result leaves delivery unconfirmed.
// `details` is logged, so only capture's reason-code shape passes through.
async function notStored(response: Response, uuid: string): Promise<string | null> {
  let outcome: {result?: string; details?: string} | undefined
  try {
    const body = (await response.json()) as {results?: Record<string, {result?: string; details?: string}>}
    outcome = body.results?.[uuid]
  } catch {
    return 'unconfirmed (unreadable response)'
  }
  if (outcome?.result === 'ok' || outcome?.result === 'warning') {
    return null
  }
  if (!outcome) {
    return 'unconfirmed (no result for the event)'
  }
  const result = outcome.result === 'drop' || outcome.result === 'retry' ? outcome.result : 'unrecognized'
  const details =
    typeof outcome.details === 'string' && /^[a-z0-9_]{1,80}$/.test(outcome.details) ? outcome.details : 'no details'
  return `${result} (${details})`
}
