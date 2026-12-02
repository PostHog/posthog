import { SELF } from 'cloudflare:test'
import { describe, expect, it } from 'vitest'

import { MCP_SERVER_VERSION } from '@/lib/constants'
import { SERVER_CARD } from '@/lib/server-card'
import { MODERN_PROTOCOL_VERSIONS } from '@/lib/stateless-protocol'

describe('MCP Server Card', () => {
    it('serves the card without auth', async () => {
        const response = await SELF.fetch('https://mcp.posthog.com/mcp/server-card', {
            headers: { Accept: 'application/mcp-server-card+json' },
        })

        expect(response.status).toBe(200)
        expect(response.headers.get('content-type')).toBe('application/mcp-server-card+json')
        expect(response.headers.get('access-control-allow-origin')).toBe('*')
        expect(response.headers.get('cache-control')).toBe('public, max-age=3600')
        expect(await response.json()).toEqual(SERVER_CARD)
    })

    it('answers CORS preflight', async () => {
        const response = await SELF.fetch('https://mcp.posthog.com/mcp/server-card', { method: 'OPTIONS' })

        expect(response.status).toBe(204)
        expect(response.headers.get('access-control-allow-methods')).toBe('GET')
    })

    it('rejects writes', async () => {
        const response = await SELF.fetch('https://mcp.posthog.com/mcp/server-card', { method: 'POST' })

        expect(response.status).toBe(405)
    })

    it('matches what the server reports at runtime', () => {
        expect(SERVER_CARD.$schema).toBe('https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json')
        expect(SERVER_CARD.name).toMatch(/^[a-zA-Z0-9.-]+\/[a-zA-Z0-9._-]+$/)
        expect(SERVER_CARD.description.length).toBeLessThanOrEqual(100)
        expect(SERVER_CARD.version).toBe(MCP_SERVER_VERSION)
        expect(SERVER_CARD.remotes).toEqual([
            {
                type: 'streamable-http',
                url: 'https://mcp.posthog.com/mcp',
                supportedProtocolVersions: [...MODERN_PROTOCOL_VERSIONS],
            },
        ])
    })
})
