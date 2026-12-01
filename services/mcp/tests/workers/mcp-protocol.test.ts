import { SELF } from 'cloudflare:test'
import { describe, expect, it } from 'vitest'

// HTTP-layer integration tests for the Cloudflare Workers entry point.
//
// The Worker is a stateless edge router: it terminates OAuth, validates tokens,
// and proxies `/mcp` to the Hono runtime. This suite covers that entry-point
// HTTP behavior (OAuth metadata, auth challenges, redirects) — the full MCP
// protocol loop is exercised against the Hono runtime in
// `tests/hono/mcp-protocol.test.ts`.
describe('MCP HTTP entry point (Cloudflare Workers)', () => {
    describe('OAuth Protected Resource Metadata (RFC 9728)', () => {
        it('returns metadata advertising scopes_supported for /mcp', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/.well-known/oauth-protected-resource/mcp')

            expect(response.status).toBe(200)
            expect(response.headers.get('content-type')).toContain('application/json')
            const body = (await response.json()) as Record<string, unknown>
            expect(body.resource).toBe('https://mcp.posthog.com/mcp')
            expect(Array.isArray(body.authorization_servers)).toBe(true)
            expect(Array.isArray(body.scopes_supported)).toBe(true)
            expect((body.scopes_supported as string[]).length).toBeGreaterThan(0)
            expect(body.bearer_methods_supported).toEqual(['header'])
        })

        it('returns metadata for /sse with the same shape', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/.well-known/oauth-protected-resource/sse')

            expect(response.status).toBe(200)
            const body = (await response.json()) as Record<string, unknown>
            expect(body.resource).toBe('https://mcp.posthog.com/sse')
        })

        it('allows CORS from PostHog app origins for consent-page metadata fetch', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/.well-known/oauth-protected-resource/mcp', {
                headers: { Origin: 'https://us.posthog.com' },
            })

            expect(response.status).toBe(200)
            expect(response.headers.get('Access-Control-Allow-Origin')).toBe('https://us.posthog.com')
            expect(response.headers.get('Vary')).toBe('Origin')
        })

        it('answers OPTIONS preflight for PostHog app origins', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/.well-known/oauth-protected-resource/mcp', {
                method: 'OPTIONS',
                headers: {
                    Origin: 'https://us.posthog.com',
                    'Access-Control-Request-Method': 'GET',
                },
            })

            expect(response.status).toBe(204)
            expect(response.headers.get('Access-Control-Allow-Origin')).toBe('https://us.posthog.com')
        })
    })

    describe('Authentication challenges', () => {
        it('returns 401 with WWW-Authenticate Bearer + resource_metadata when no token', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/mcp', { method: 'POST' })

            expect(response.status).toBe(401)
            const challenge = response.headers.get('WWW-Authenticate') || ''
            expect(challenge).toContain('Bearer')
            expect(challenge).toContain('resource_metadata=')
            expect(challenge).toContain('/.well-known/oauth-protected-resource/mcp')
        })

        it('returns 401 for malformed bearer tokens (wrong prefix)', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/mcp', {
                method: 'POST',
                headers: { Authorization: 'Bearer not_a_posthog_token' },
            })

            expect(response.status).toBe(401)
            expect(await response.text()).toContain('Invalid token')
        })

        it('returns 401 for JWTs without typ: at+jwt (not an ID-JAG token)', async () => {
            const headerB64 = btoa('{"typ":"JWT","alg":"HS256"}')
                .replace(/=+$/, '')
                .replace(/\+/g, '-')
                .replace(/\//g, '_')
            const response = await SELF.fetch('https://mcp.posthog.com/mcp', {
                method: 'POST',
                headers: { Authorization: `Bearer ${headerB64}.eyJzdWIiOiJ4In0.sig` },
            })

            expect(response.status).toBe(401)
            expect(await response.text()).toContain('Invalid token')
        })

        it.each(['at+jwt', 'posthog-workload+jwt'])('passes the gate for access tokens with typ %s', async (typ) => {
            // The MCP gate only checks the header. Signature verification happens
            // downstream against the PostHog API (`IDJagAccessTokenAuthentication`).
            // Here we assert the response is NOT the gate's "Invalid token" 401 —
            // anything else (init failure against a missing PostHog API, etc.) is
            // acceptable since this test exercises only the gate.
            const headerB64 = btoa(JSON.stringify({ typ, alg: 'RS256' }))
                .replace(/=+$/, '')
                .replace(/\+/g, '-')
                .replace(/\//g, '_')
            const payloadB64 = btoa('{"sub":"example.com:user@example.com"}')
                .replace(/=+$/, '')
                .replace(/\+/g, '-')
                .replace(/\//g, '_')
            const response = await SELF.fetch('https://mcp.posthog.com/mcp', {
                method: 'POST',
                headers: { Authorization: `Bearer ${headerB64}.${payloadB64}.sig` },
            })

            expect(await response.text()).not.toContain('Invalid token')
        })

        it('sends a project secret API key to the business knowledge URL', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/mcp?project_id=1', {
                method: 'POST',
                headers: { Authorization: 'Bearer phs_test_key' },
            })

            expect(response.status).toBe(400)
            expect(await response.text()).toContain('https://mcp.posthog.com/mcp/business-knowledge')
        })

        it.each([
            ['no credential', undefined],
            ['a personal API key', 'Bearer phx_test_key'],
        ])('asks for a project secret API key on the business knowledge URL with %s', async (_, authorization) => {
            const response = await SELF.fetch('https://mcp.posthog.com/mcp/business-knowledge', {
                method: 'POST',
                headers: authorization ? { Authorization: authorization } : {},
            })

            expect(response.status).toBe(401)
            expect(await response.text()).toContain('project secret API key')
            // An OAuth challenge would start a sign-in that cannot produce a project secret API key.
            expect(response.headers.get('WWW-Authenticate')).toBeNull()
        })
    })

    describe('Authorization server redirects', () => {
        it('redirects /.well-known/oauth-authorization-server to the auth server', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/.well-known/oauth-authorization-server', {
                redirect: 'manual',
            })

            expect(response.status).toBe(302)
            const location = response.headers.get('location') || ''
            expect(location).toContain('/.well-known/oauth-authorization-server')
        })

        it('rewrites /register to /oauth/register with a 307 (preserves POST)', async () => {
            const response = await SELF.fetch('https://mcp.posthog.com/register', {
                method: 'POST',
                redirect: 'manual',
            })

            expect(response.status).toBe(307)
            const location = response.headers.get('location') || ''
            expect(location).toContain('/oauth/register')
        })
    })
})
