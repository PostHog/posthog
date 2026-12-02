import { ErrorCode, McpError } from '@modelcontextprotocol/sdk/types.js'
import { describe, expect, it } from 'vitest'

import { cardActions, checksFirstEvent, checkStep, FIRST_EVENT_CHECK_LIMIT_MS } from '@/ui-apps/apps/get-started-card'

const ISSUED_AT = '2026-12-01T12:00:00.000Z'

describe('get-started card', () => {
    it.each([
        { shellAccess: 'yes', github: true, expected: ['copy_hog_prompt', 'connect_github', 'copy_snippet'] },
        { shellAccess: 'maybe', github: true, expected: ['copy_hog_prompt', 'connect_github', 'copy_snippet'] },
        { shellAccess: 'no', github: true, expected: ['connect_github', 'copy_snippet', 'copy_hog_prompt'] },
        { shellAccess: 'no', github: false, expected: ['copy_snippet', 'copy_hog_prompt'] },
    ] as const)(
        'orders the actions for shell access $shellAccess with a GitHub link: $github',
        ({ shellAccess, github, expected }) => {
            expect(
                cardActions({
                    shell_access: shellAccess,
                    github_connect_url: github ? 'https://us.posthog.com/integrations/connect/github/' : null,
                })
            ).toEqual(expected)
        }
    )

    it.each([
        {
            card: 'a card without events, a minute after the server built it',
            hasEvents: false,
            ageMs: 60_000,
            expected: true,
        },
        {
            card: 'a card without events, past the check window',
            hasEvents: false,
            ageMs: FIRST_EVENT_CHECK_LIMIT_MS,
            expected: false,
        },
        { card: 'a card that already shows the first event', hasEvents: true, ageMs: 60_000, expected: false },
    ])('checks for the first event on $card: $expected', ({ hasEvents, ageMs, expected }) => {
        expect(checksFirstEvent({ has_events: hasEvents, issued_at: ISSUED_AT }, Date.parse(ISSUED_AT) + ageMs)).toBe(
            expected
        )
    })

    it.each([
        {
            answer: 'a first call that times out',
            input: { error: new McpError(ErrorCode.RequestTimeout, 'Request timed out', { timeout: 15_000 }) },
            failures: 0,
            expected: { state: 'checking', failures: 1 },
        },
        {
            answer: 'a host that has no tools/call handler for apps',
            input: { error: new McpError(ErrorCode.MethodNotFound, 'Method not found') },
            failures: 0,
            expected: { state: 'stopped', reason: 'unsupported' },
        },
        {
            answer: 'a call the host fails to pass on',
            input: { error: new McpError(ErrorCode.InternalError, 'Tool call failed') },
            failures: 0,
            expected: { state: 'checking', failures: 1 },
        },
        {
            answer: 'a third failure in a row',
            input: { error: new McpError(ErrorCode.RequestTimeout, 'Request timed out', { timeout: 15_000 }) },
            failures: 2,
            expected: { state: 'stopped', reason: 'errors' },
        },
        {
            answer: 'an error result',
            input: { card: null, isError: true },
            failures: 0,
            expected: { state: 'checking', failures: 1 },
        },
        {
            answer: 'the same project, still without events',
            input: { card: { project_id: 7, has_events: false } },
            failures: 2,
            expected: { state: 'checking', failures: 0 },
        },
        {
            answer: 'the same project with its first event',
            input: { card: { project_id: 7, has_events: true } },
            failures: 0,
            expected: { state: 'received' },
        },
        {
            answer: 'another project that has events',
            input: { card: { project_id: 8, has_events: true } },
            failures: 0,
            expected: { state: 'stopped', reason: 'other_project' },
        },
    ] as const)('steps on $answer', ({ input, failures, expected }) => {
        expect(checkStep(input, { failures, projectId: 7 })).toEqual(expected)
    })
})
