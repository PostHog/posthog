import { describe, expect, it } from 'vitest'

import { deriveSessionIdFromClientConversation, readClientConversation } from '@/lib/client-conversation'

const CODEX_ID = '0199a5b2-7c3d-7e4f-8a9b-0c1d2e3f4a5b'

describe('client conversation ids', () => {
    it.each([
        // Vectors shared with the SDKs' acceptance tests, so every implementation derives the same session.
        { key: 'openai/session', id: 'v1/conv-example-0001', sessionId: 'ses_2f5d35b7108d17c807766f2f769a1e8c' },
        { key: 'openai/session', id: 'v1/conv-example-0002', sessionId: 'ses_2f5d376a108d1c81981437baef65d7fd' },
        { key: 'com.anthropic/session', id: 'conv-example-0003', sessionId: 'ses_c17a08a8c1b6d9f73938338cab87f78f' },
        { key: 'gen_ai.conversation.id', id: 'conv-example-0004', sessionId: 'ses_881d659a466ca5f7ff38c86ae42f638f' },
    ])('derives $sessionId from $key', ({ key, id, sessionId }) => {
        expect(deriveSessionIdFromClientConversation({ key, id })).toBe(sessionId)
    })

    it.each([
        {
            label: 'ChatGPT',
            client: { userAgent: 'openai-mcp/1.0.0 (ChatGPT)' },
            meta: { 'openai/session': 'v1/conv-example-0001' },
            expected: { key: 'openai/session', id: 'v1/conv-example-0001' },
        },
        {
            label: 'another OpenAI client',
            client: { userAgent: 'openai-mcp/1.0.0' },
            meta: { 'openai/session': 'v1/conv-example-0002' },
            expected: { key: 'openai/session', id: 'v1/conv-example-0002' },
        },
        {
            label: 'Codex through the hosted connector',
            client: { userAgent: 'openai-mcp/1.0.0 (Codex)' },
            meta: { 'openai/session': 'v1/conv-example-0002' },
            expected: { key: 'openai/session', id: 'v1/conv-example-0002' },
        },
        {
            label: 'Codex CLI by User-Agent, lowercasing the UUID',
            client: { userAgent: 'codex-mcp-client/0.50.0' },
            meta: { sessionId: CODEX_ID.toUpperCase() },
            expected: { key: 'sessionId', id: CODEX_ID },
        },
        {
            label: 'Codex CLI by client name',
            client: { clientName: 'codex-mcp-client' },
            meta: { sessionId: CODEX_ID },
            expected: { key: 'sessionId', id: CODEX_ID },
        },
        {
            label: 'VS Code',
            client: { userAgent: 'Visual Studio Code - Insiders/1.100.0' },
            meta: { 'vscode.conversationId': CODEX_ID },
            expected: { key: 'vscode.conversationId', id: CODEX_ID },
        },
        {
            label: 'Claude.ai by its versionless User-Agent',
            client: { userAgent: 'Claude-User' },
            meta: { 'com.anthropic/session': 'conv-example-0003' },
            expected: { key: 'com.anthropic/session', id: 'conv-example-0003' },
        },
        {
            label: 'Claude Code by User-Agent',
            client: { userAgent: 'claude-code/2.0.0 (cli)' },
            meta: { 'com.anthropic/session': 'conv-example-0003' },
            expected: { key: 'com.anthropic/session', id: 'conv-example-0003' },
        },
        {
            label: 'Claude.ai by client name',
            client: { clientName: 'Anthropic/ClaudeAI' },
            meta: { 'com.anthropic/session': 'conv-example-0003' },
            expected: { key: 'com.anthropic/session', id: 'conv-example-0003' },
        },
        {
            label: 'Cursor by User-Agent',
            client: { userAgent: 'Cursor/2.0.0' },
            meta: { 'gen_ai.conversation.id': 'conv-example-0004' },
            expected: { key: 'gen_ai.conversation.id', id: 'conv-example-0004' },
        },
        {
            label: 'Cursor by client name',
            client: { clientName: 'cursor-vscode' },
            meta: { 'gen_ai.conversation.id': 'conv-example-0004' },
            expected: { key: 'gen_ai.conversation.id', id: 'conv-example-0004' },
        },
        {
            label: 'nothing from an unrecognized client',
            client: { userAgent: 'some-agent/1.0', clientName: 'some-agent' },
            meta: { 'openai/session': 'v1/conv', sessionId: CODEX_ID, 'gen_ai.conversation.id': 'conv' },
            expected: undefined,
        },
        {
            label: "nothing from another row's key",
            client: { userAgent: 'Cursor/2.0.0' },
            meta: { 'com.anthropic/session': 'conv-example-0003' },
            expected: undefined,
        },
        {
            label: 'nothing for a Claude-User prefix that is not the whole User-Agent',
            client: { userAgent: 'Claude-User-Proxy/1.0' },
            meta: { 'com.anthropic/session': 'conv-example-0003' },
            expected: undefined,
        },
        {
            label: 'nothing for a printable id over 128 characters',
            client: { userAgent: 'Claude-User' },
            meta: { 'com.anthropic/session': 'a'.repeat(129) },
            expected: undefined,
        },
        {
            label: 'nothing for a non-ASCII id',
            client: { userAgent: 'Cursor/2.0.0' },
            meta: { 'gen_ai.conversation.id': 'conv-é' },
            expected: undefined,
        },
        {
            label: 'nothing for a Codex id that is not a UUID',
            client: { userAgent: 'codex-mcp-client/0.50.0' },
            meta: { sessionId: 'abc' },
            expected: undefined,
        },
        {
            label: 'nothing for the nil UUID',
            client: { clientName: 'codex-mcp-client' },
            meta: { sessionId: '00000000-0000-0000-0000-000000000000' },
            expected: undefined,
        },
        {
            label: 'nothing when there is no _meta',
            client: { userAgent: 'Claude-User' },
            meta: undefined,
            expected: undefined,
        },
    ])('reads $label', ({ client, meta, expected }) => {
        expect(readClientConversation(client, meta)).toEqual(expected)
    })
})
