// MCP Server Card (SEP-2127), built from `server.json` so the card and our MCP Registry entry cannot drift.
// Only the Cloud Worker serves it: self-hosted deployments would otherwise advertise mcp.posthog.com.
import { SUPPORTED_PROTOCOL_VERSIONS } from '@modelcontextprotocol/sdk/types.js'

import serverJson from '../../server.json'
import { MODERN_PROTOCOL_VERSIONS } from './stateless-protocol'

export const SERVER_CARD_PATH = '/mcp/server-card'

const SERVER_CARD_MEDIA_TYPE = 'application/mcp-server-card+json'
const SERVER_CARD_SCHEMA_URL = 'https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json'

// Unlike `server/discover`, which lists only versions selectable through per-request `_meta`, the card
// describes the endpoint, which also accepts legacy versions through the `initialize` handshake.
const ENDPOINT_PROTOCOL_VERSIONS = [...new Set([...MODERN_PROTOCOL_VERSIONS, ...SUPPORTED_PROTOCOL_VERSIONS])]

const { $schema: _registrySchema, remotes, ...identity } = serverJson

export const SERVER_CARD = {
    $schema: SERVER_CARD_SCHEMA_URL,
    ...identity,
    remotes: remotes.map((remote) => ({ ...remote, supportedProtocolVersions: ENDPOINT_PROTOCOL_VERSIONS })),
}

const SERVER_CARD_BODY = JSON.stringify(SERVER_CARD)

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
