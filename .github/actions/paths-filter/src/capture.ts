import {randomUUID} from 'crypto'

const CAPTURE_URL = 'https://us.i.posthog.com/i/v1/analytics/events'
const SDK_INFO = 'posthog-paths-filter/1.0.0'

export interface CaptureEvent {
  event: string
  distinctId: string
  properties: Record<string, unknown>
}

// One attempt with no retry, because telemetry must never hold or fail the change-detection job.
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

// A body that cannot be read counts as stored, because the 2xx status already says capture accepted the request.
async function notStored(response: Response, uuid: string): Promise<string | null> {
  let outcome: {result?: string; details?: string} | undefined
  try {
    const body = (await response.json()) as {results?: Record<string, {result?: string; details?: string}>}
    outcome = body.results?.[uuid]
  } catch {
    return null
  }
  if (outcome?.result === 'drop' || outcome?.result === 'retry') {
    return `${outcome.result} (${outcome.details ?? 'no details'})`
  }
  return null
}
