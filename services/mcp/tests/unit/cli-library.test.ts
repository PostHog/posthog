import { beforeAll, describe, expect, it } from 'vitest'

import { createApiToolLibrary, toApiToolError } from '@/cli/library'
import type { ApiToolLibrary } from '@/cli/library-types'
import {
    ExecCommandError,
    MCPToolResultError,
    PostHogApiError,
    PostHogPermissionError,
    PostHogRateLimitError,
    PostHogValidationError,
    wrapError,
} from '@/lib/errors'
import { getToolDefinition } from '@/tools/toolDefinitions'

describe('CLI tool library', () => {
    let library: ApiToolLibrary
    beforeAll(async () => {
        library = await createApiToolLibrary()
    })

    it('describes every tool with its catalog group and required scopes', () => {
        const tools = library.tools()

        expect(tools.length).toBeGreaterThan(0)
        for (const tool of tools) {
            const definition = getToolDefinition(tool.name)
            expect(tool.group).toBe(definition.category)
            expect(tool.requiredScopes).toEqual(definition.required_scopes ?? [])
            expect(tool.requiresAiConsent).toBe(definition.requires_ai_consent === true)
        }
        expect(tools.some((tool) => tool.requiresAiConsent)).toBe(true)
    })

    it.each([
        ['accepts valid input', { limit: 5 }, true],
        ['rejects input of the wrong type, naming the field', { limit: 'five' }, false],
    ])('validation %s', (_name, input, valid) => {
        const result = library.validate('feature-flag-get-all', input)

        expect(result.valid).toBe(valid)
        if (!result.valid) {
            expect(result.error).toContain('limit')
        }
    })

    it.each([
        { flags: { 'warehouse-multi-destination': true }, shown: true },
        { flags: { 'warehouse-multi-destination': false }, shown: false },
        { flags: undefined, shown: false },
    ])('shows a tool behind a feature flag only when the flag is on: $flags', async ({ flags, shown }) => {
        const asked: string[][] = []
        const gated = await createApiToolLibrary(
            flags
                ? {
                      featureFlags: async (keys) => {
                          asked.push(keys)
                          return flags
                      },
                  }
                : {}
        )

        expect(gated.tools().some((tool) => tool.name === 'external-data-destinations-connect-link')).toBe(shown)
        expect(asked).toEqual(flags ? [expect.arrayContaining(['warehouse-multi-destination'])] : [])
    })

    it('lists the scopes a key is missing for a tool', () => {
        expect(library.missingScopes(['feature_flag:read'], ['feature_flag:read', 'insight:write'])).toEqual([
            'insight:write',
        ])
    })

    const request = { url: 'https://us.posthog.com/api/x', method: 'GET' }
    it.each([
        [
            'a refusal keeps the scope PostHog named',
            new PostHogPermissionError({ detail: 'denied', missingScope: 'insight:write', ...request }),
            { code: 'permission_denied', status: 403, missingScope: 'insight:write' },
        ],
        [
            'a rate limit is not a plain API error',
            new PostHogRateLimitError({ body: '', retryAfterSeconds: 5, ...request }),
            { code: 'rate_limited', status: 429 },
        ],
        [
            'an API error keeps the DRF detail out of the message',
            new PostHogApiError({ status: 404, statusText: 'Not Found', body: '{"detail":"Not found."}', ...request }),
            {
                code: 'api_error',
                status: 404,
                message: expect.not.stringContaining('Not found.'),
                detail: 'Not found.',
            },
        ],
        [
            'an API error passes on no part of a body that is not DRF JSON',
            new PostHogApiError({ status: 502, statusText: 'Bad Gateway', body: '<html>proxy</html>', ...request }),
            { code: 'api_error', status: 502, message: expect.not.stringContaining('proxy'), detail: undefined },
        ],
        [
            'a validation error keeps the detail and the field apart from the message',
            new PostHogValidationError({
                detail: 'Enter a number.',
                attr: 'limit',
                code: 'invalid',
                extra: undefined,
                ...request,
            }),
            {
                code: 'validation_error',
                message: expect.not.stringContaining('Enter a number.'),
                detail: 'Enter a number. (field: limit)',
            },
        ],
        [
            'a wrapped refusal keeps its scope',
            wrapError(
                'Failed to get organizations',
                new PostHogPermissionError({ detail: 'denied', missingScope: 'organization:read', ...request })
            ),
            { code: 'permission_denied', missingScope: 'organization:read' },
        ],
        [
            'a failed backend tool keeps its error type',
            new MCPToolResultError('Too many queries', 'rate_limited'),
            { code: 'rate_limited' },
        ],
        [
            'a missing confirmation keeps its own code',
            new ExecCommandError('needs --confirm', 'needs_confirmation'),
            { code: 'needs_confirmation' },
        ],
    ])('maps %s', (_name, error, expected) => {
        expect(toApiToolError(error)).toMatchObject(expected)
    })
})
