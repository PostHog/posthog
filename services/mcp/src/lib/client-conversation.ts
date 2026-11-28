/**
 * Client conversation ids: a value an MCP client puts in a `tools/call` request's `_meta` to name
 * the conversation the call belongs to. Ported from `@posthog/mcp`'s `client-conversation.ts`, row
 * for row, so `$session_id` matches what the SDKs derive. Delete this once the SDK reads all six
 * rows from the `requestMeta` it takes on `captureToolCall`.
 *
 * A row's key is read only from a request its recognition rule matches, so a generic key such as
 * Codex's `sessionId` is never read from a client that means something else by it.
 */

export interface ClientConversation {
    key: string
    id: string
}

export interface ClientSignals {
    userAgent?: string | undefined
    clientName?: string | undefined
}

interface ClientConversationRow {
    key: string
    readValue: (value: unknown) => string | undefined
    recognizes: (client: ClientSignals) => boolean
}

const PRINTABLE_ASCII_UP_TO_128 = /^[\x20-\x7e]{1,128}$/
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const NIL_UUID = '00000000-0000-0000-0000-000000000000'
const CHATGPT_USER_AGENT = /^openai-mcp\/[^\s(]*\s*\(\s*chatgpt\s*[;,)]/i
const VSCODE_PRODUCT_NAMES = ['Visual Studio Code', 'Visual Studio Code - Insiders']

function readPrintableId(value: unknown): string | undefined {
    return typeof value === 'string' && PRINTABLE_ASCII_UP_TO_128.test(value) ? value : undefined
}

function readUuid(value: unknown): string | undefined {
    if (typeof value !== 'string') {
        return undefined
    }
    const lowered = value.toLowerCase()
    return UUID.test(lowered) && lowered !== NIL_UUID ? lowered : undefined
}

function userAgentIs(client: ClientSignals, userAgent: string): boolean {
    return client.userAgent?.toLowerCase() === userAgent.toLowerCase()
}

function userAgentStartsWith(client: ClientSignals, prefixes: string[]): boolean {
    const userAgent = client.userAgent?.toLowerCase()
    return userAgent !== undefined && prefixes.some((prefix) => userAgent.startsWith(prefix.toLowerCase()))
}

function clientNameIs(client: ClientSignals, names: string[]): boolean {
    const clientName = client.clientName?.toLowerCase()
    return clientName !== undefined && names.some((name) => name.toLowerCase() === clientName)
}

/** Checked in this order; the first row that recognizes a request is its client's row. */
const CLIENT_CONVERSATION_ROWS: readonly ClientConversationRow[] = [
    {
        key: 'openai/session',
        readValue: readPrintableId,
        recognizes: (client) => client.userAgent !== undefined && CHATGPT_USER_AGENT.test(client.userAgent),
    },
    {
        key: 'openai/session',
        readValue: readPrintableId,
        recognizes: (client) => userAgentStartsWith(client, ['openai-mcp/']),
    },
    {
        key: 'sessionId',
        readValue: readUuid,
        recognizes: (client) =>
            userAgentStartsWith(client, ['codex-mcp-client/']) || clientNameIs(client, ['codex-mcp-client']),
    },
    {
        key: 'vscode.conversationId',
        readValue: readUuid,
        recognizes: (client) =>
            userAgentStartsWith(
                client,
                VSCODE_PRODUCT_NAMES.map((name) => `${name}/`)
            ) || clientNameIs(client, VSCODE_PRODUCT_NAMES),
    },
    {
        key: 'com.anthropic/session',
        readValue: readPrintableId,
        recognizes: (client) =>
            userAgentIs(client, 'Claude-User') ||
            userAgentStartsWith(client, ['claude-code/']) ||
            clientNameIs(client, ['Anthropic/ClaudeAI', 'claude-code']),
    },
    {
        key: 'gen_ai.conversation.id',
        readValue: readPrintableId,
        recognizes: (client) =>
            userAgentStartsWith(client, ['Cursor/']) || clientNameIs(client, ['Cursor', 'cursor-vscode']),
    },
]

export function readClientConversation(client: ClientSignals, meta: unknown): ClientConversation | undefined {
    const row = CLIENT_CONVERSATION_ROWS.find((candidate) => candidate.recognizes(client))
    if (!row || !meta || typeof meta !== 'object') {
        return undefined
    }
    const id = row.readValue((meta as Record<string, unknown>)[row.key])
    return id === undefined ? undefined : { key: row.key, id }
}

/** Keyed so two clients' ids never share a hash input. */
export function deriveSessionIdFromClientConversation({ key, id }: ClientConversation): string {
    const input = `${key}:${id}`
    return `ses_${fnv1aHex(input)}${fnv1aHex(`${input}::salt`)}`
}

function fnv1aHex(input: string): string {
    // 64-bit FNV-1a implemented with two 32-bit halves to stay within safe-integer range.
    let h1 = 0x84222325
    let h2 = 0xcbf29ce4
    for (let i = 0; i < input.length; i++) {
        const c = input.charCodeAt(i)
        h1 = Math.imul(h1 ^ c, 0x000001b3)
        h2 = Math.imul(h2 ^ c, 0x00000193)
    }
    return (h1 >>> 0).toString(16).padStart(8, '0') + (h2 >>> 0).toString(16).padStart(8, '0')
}
