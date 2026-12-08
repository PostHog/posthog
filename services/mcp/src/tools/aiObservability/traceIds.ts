// Trace ids are free-form and can hold a "/", so the trace endpoints take the unpadded base64url of the
// id's UTF-8 bytes as the path segment. Keep in sync with encodeTraceIdSegment in
// products/ai_observability/frontend/redesign/trace/traceIdSegment.ts and decode_url_segment in
// products/ai_observability/backend/logic/traces/url_segments.py.
export function encodeTraceIdSegment(traceId: string): string {
    const binary = Array.from(new TextEncoder().encode(traceId), (byte) => String.fromCharCode(byte)).join('')
    return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

// kea-router decodes the pathname before matching, so the trace scene expects the id encoded twice,
// as urls.aiObservabilityTrace does.
function encodePathSegmentTwice(value: string): string {
    const encode = (text: string): string =>
        encodeURIComponent(text).replace(/[!'()*]/g, (char) => `%${char.charCodeAt(0).toString(16).toUpperCase()}`)
    return encode(encode(value))
}

// URL parsing drops a "." or ".." path segment, so an id made only of dots gets its dots encoded twice too.
function keepDotSegment(segment: string): string {
    return segment === '.' || segment === '..' ? segment.replaceAll('.', '%252E') : segment
}

/** The web session page's path, encoded as urls.aiObservabilitySession encodes it. */
export function sessionPagePath(sessionId: string, firstSeen: string | undefined): string {
    const segment = sessionId.replace(/[^A-Za-z0-9\-_~.@()!'|:]/gu, (char) =>
        char === ' ' ? '%20' : encodeURIComponent(encodeURIComponent(char))
    )
    return `/ai-observability/sessions/${keepDotSegment(segment)}${firstSeen ? `?${new URLSearchParams({ timestamp: firstSeen })}` : ''}`
}

/** The web trace page's path, with the timestamp that lets an old trace load. */
export function tracePagePath(traceId: string, createdAt: string | undefined, nodeId?: string): string {
    const query = new URLSearchParams()
    if (createdAt) {
        query.set('timestamp', createdAt)
    }
    if (nodeId) {
        query.set('event', nodeId)
    }
    const search = query.toString()
    return `/ai-observability/traces/${keepDotSegment(encodePathSegmentTwice(traceId))}${search ? `?${search}` : ''}`
}
