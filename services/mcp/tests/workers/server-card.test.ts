import { SELF } from 'cloudflare:test'
import { describe, expect, it } from 'vitest'

import { MCP_SERVER_VERSION } from '@/lib/constants'
import { MODERN_PROTOCOL_VERSIONS } from '@/lib/stateless-protocol'

const CARD_URL = 'https://mcp.posthog.com/mcp/server-card'

describe('MCP Server Card', () => {
    it('serves a card that matches what the server reports at runtime, without auth', async () => {
        const response = await SELF.fetch(CARD_URL, { headers: { Accept: 'application/mcp-server-card+json' } })

        expect(response.status).toBe(200)
        expect(response.headers.get('content-type')).toBe('application/mcp-server-card+json')
        expect(response.headers.get('access-control-allow-origin')).toBe('*')
        expect(response.headers.get('cache-control')).toBe('public, max-age=3600')

        const card = (await response.json()) as Record<string, any>
        expect(card.$schema).toBe('https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json')
        expect(card.name).toBe('com.posthog/mcp')
        expect(card.description.length).toBeLessThanOrEqual(100)
        expect(card.version).toBe(MCP_SERVER_VERSION)
        expect(card.remotes).toEqual([
            {
                type: 'streamable-http',
                url: 'https://mcp.posthog.com/mcp',
                supportedProtocolVersions: [...MODERN_PROTOCOL_VERSIONS],
            },
        ])
    })

    it('advertises the host it was requested on', async () => {
        const response = await SELF.fetch('https://mcp-eu.posthog.com/mcp/server-card')

        const card = (await response.json()) as Record<string, any>
        expect(card.remotes[0].url).toBe('https://mcp-eu.posthog.com/mcp')
    })

    it('answers CORS preflight and rejects writes', async () => {
        const preflight = await SELF.fetch(CARD_URL, { method: 'OPTIONS' })
        expect(preflight.status).toBe(204)
        expect(preflight.headers.get('access-control-allow-methods')).toBe('GET')

        const write = await SELF.fetch(CARD_URL, { method: 'POST' })
        expect(write.status).toBe(405)
    })
})
