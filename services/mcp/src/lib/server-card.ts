// MCP Server Card (SEP-2127): static metadata that lets clients discover this
// server before they connect. posthog.com/.well-known/ai-catalog.json points here.
// Spec: https://github.com/modelcontextprotocol/ext-server-card/blob/main/docs/discovery.md
//
// The card is derived from `server.json` (our MCP Registry entry) so the two
// cannot drift. Protocol versions mirror `server/discover`'s `supportedVersions`,
// which the spec requires the card not to contradict.

import serverJson from '../../server.json'
import { MODERN_PROTOCOL_VERSIONS } from './stateless-protocol'

// `<streamable-http-url>/server-card`, the location MCP reserves for the card.
export const SERVER_CARD_PATH = '/mcp/server-card'

const SERVER_CARD_MEDIA_TYPE = 'application/mcp-server-card+json'
const SERVER_CARD_SCHEMA_URL = 'https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json'

const { $schema: _registrySchema, remotes, ...identity } = serverJson

export const SERVER_CARD = {
    $schema: SERVER_CARD_SCHEMA_URL,
    ...identity,
    remotes: remotes.map((remote) => ({ ...remote, supportedProtocolVersions: [...MODERN_PROTOCOL_VERSIONS] })),
}

const SERVER_CARD_BODY = JSON.stringify(SERVER_CARD)

// The card is public, read-only metadata, so the spec requires open CORS.
const CORS_HEADERS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET',
    'Access-Control-Allow-Headers': 'Content-Type',
}

export function serverCardResponse(request: Request): Response {
    if (request.method === 'OPTIONS') {
        return new Response(null, { status: 204, headers: CORS_HEADERS })
    }
    if (request.method !== 'GET' && request.method !== 'HEAD') {
        return new Response(null, { status: 405, headers: { Allow: 'GET, HEAD, OPTIONS', ...CORS_HEADERS } })
    }
    return new Response(SERVER_CARD_BODY, {
        headers: {
            'Content-Type': SERVER_CARD_MEDIA_TYPE,
            'Cache-Control': 'public, max-age=3600',
            ...CORS_HEADERS,
        },
    })
}
