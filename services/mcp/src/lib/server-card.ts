// MCP Server Card (SEP-2127), built from `server.json` so the card and our MCP Registry entry
// cannot drift. Protocol versions mirror `server/discover`, which the spec says the card must not contradict.
import serverJson from '../../server.json'
import { getPublicUrl } from './routing'
import { MODERN_PROTOCOL_VERSIONS } from './stateless-protocol'

export const SERVER_CARD_PATH = '/mcp/server-card'

const SERVER_CARD_MEDIA_TYPE = 'application/mcp-server-card+json'
const SERVER_CARD_SCHEMA_URL = 'https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json'

const CORS_HEADERS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET',
    'Access-Control-Allow-Headers': 'Content-Type',
}

const { $schema: _registrySchema, remotes: _registryRemotes, ...identity } = serverJson

// The endpoint comes from the request, so a self-hosted deployment advertises itself, not PostHog Cloud.
export function buildServerCard(request: Request): Record<string, unknown> {
    return {
        $schema: SERVER_CARD_SCHEMA_URL,
        ...identity,
        remotes: [
            {
                type: 'streamable-http',
                url: new URL('/mcp', getPublicUrl(request)).toString(),
                supportedProtocolVersions: [...MODERN_PROTOCOL_VERSIONS],
            },
        ],
    }
}

export function serverCardResponse(request: Request): Response {
    if (request.method === 'OPTIONS') {
        return new Response(null, { status: 204, headers: CORS_HEADERS })
    }
    if (request.method !== 'GET' && request.method !== 'HEAD') {
        return new Response(null, { status: 405, headers: { Allow: 'GET, HEAD, OPTIONS', ...CORS_HEADERS } })
    }
    return new Response(JSON.stringify(buildServerCard(request)), {
        headers: {
            'Content-Type': SERVER_CARD_MEDIA_TYPE,
            'Cache-Control': 'public, max-age=3600',
            ...CORS_HEADERS,
        },
    })
}
