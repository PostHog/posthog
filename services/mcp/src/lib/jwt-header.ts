function base64UrlToBase64(input: string): string {
    const replaced = input.replace(/-/g, '+').replace(/_/g, '/')
    const padding = (4 - (replaced.length % 4)) % 4
    return replaced + '='.repeat(padding)
}

// Reads the `typ` header of a JWT without verifying it. Signature verification is the PostHog API's job
// (`posthog/auth.py`); the MCP server only needs to recognize a token so it doesn't reject it at the gate.
export function jwtType(token: string): string | null {
    const segments = token.split('.')
    if (segments.length !== 3 || !segments[0]) {
        return null
    }
    try {
        const header = JSON.parse(atob(base64UrlToBase64(segments[0]))) as { typ?: unknown }
        return typeof header.typ === 'string' ? header.typ : null
    } catch {
        return null
    }
}
