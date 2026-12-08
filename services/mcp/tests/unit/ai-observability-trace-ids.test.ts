import { describe, expect, it } from 'vitest'

import { encodeTraceIdSegment, sessionPagePath, tracePagePath } from '@/tools/aiObservability/traceIds'

describe('encodeTraceIdSegment', () => {
    // Expected values are Python's urlsafe_b64encode without padding, which decode_url_segment reverses.
    it.each([
        ['trace-1', 'dHJhY2UtMQ'],
        ['org/trace/42', 'b3JnL3RyYWNlLzQy'],
        ['é/ü', 'w6kvw7w'],
        ['résumé/日本', 'csOpc3Vtw6kv5pel5pys'],
    ])('encodes %s as %s', (traceId, segment) => {
        expect(encodeTraceIdSegment(traceId)).toBe(segment)
    })
})

describe('tracePagePath', () => {
    it('encodes the id twice and carries the timestamp and step', () => {
        expect(tracePagePath('org/trace 1', '2026-12-01T10:00:00Z', 'step-2')).toBe(
            '/ai-observability/traces/org%252Ftrace%25201?timestamp=2026-12-01T10%3A00%3A00Z&event=step-2'
        )
    })
})

describe('page paths for dot-only ids', () => {
    it.each([
        ['trace', '..', (id: string) => tracePagePath(id, undefined)],
        ['session', '.', (id: string) => sessionPagePath(id, undefined)],
    ])('keep the %s id %s once the URL is parsed', (_kind, id, pagePath) => {
        const path = pagePath(id)
        expect(new URL(path, 'https://us.posthog.com').pathname).toBe(path)
    })
})

describe('sessionPagePath', () => {
    it('encodes characters outside the route charset twice and keeps the rest', () => {
        expect(sessionPagePath('hmac-sha256:v1:ab/c d', '2026-12-01T10:00:00Z')).toBe(
            '/ai-observability/sessions/hmac-sha256:v1:ab%252Fc%20d?timestamp=2026-12-01T10%3A00%3A00Z'
        )
    })
})
