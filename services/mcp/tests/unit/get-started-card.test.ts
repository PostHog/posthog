import { ErrorCode, McpError } from '@modelcontextprotocol/sdk/types.js'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
    cardActions,
    checksFirstEvent,
    checkStep,
    FIRST_EVENT_CHECK_LIMIT_MS,
    FirstEventWatch,
    sendToChat,
} from '@/ui-apps/apps/get-started-card'

const ISSUED_AT = '2026-12-01T12:00:00.000Z'

type WatchStep =
    | 'hide'
    | 'show'
    | 'first event arrives'
    | 'chat switches project'
    | 'chat switches back'
    | 'server stalls'
    | 'server answers'
    | 'check again'
    | `wait ${number} min`

async function watchCard(steps: WatchStep[], builtMinutesAgo = 0): Promise<{ checks: number; outcomes: string[] }> {
    let hidden = false
    let hasEvents = false
    let projectId = 7
    let answered = Promise.resolve()
    let answer = (): void => {}
    let checks = 0
    const outcomes: string[] = []
    const watch = new FirstEventWatch(
        {
            check: async () => {
                checks += 1
                await answered
                return { card: { project_id: projectId, has_events: hasEvents } }
            },
            isHidden: () => hidden,
            onFirstEvent: (afterWaiting) => outcomes.push(`first event, after waiting: ${afterWaiting}`),
            onBackOnProject: () => outcomes.push('back on the project'),
            onStop: (reason) => outcomes.push(`stopped: ${reason}`),
        },
        7
    )
    if (builtMinutesAgo * 60_000 < FIRST_EVENT_CHECK_LIMIT_MS) {
        watch.start(Date.now() - builtMinutesAgo * 60_000)
    } else {
        watch.startAfterWindow()
    }
    for (const step of steps) {
        if (step === 'hide' || step === 'show') {
            hidden = step === 'hide'
            watch.visibilityChanged()
        } else if (step === 'first event arrives') {
            hasEvents = true
        } else if (step === 'chat switches project') {
            projectId = 8
        } else if (step === 'chat switches back') {
            projectId = 7
        } else if (step === 'server stalls') {
            answered = new Promise((resolve) => {
                answer = resolve
            })
        } else if (step === 'server answers') {
            answer()
        } else if (step === 'check again') {
            watch.checkAgain()
        } else {
            await vi.advanceTimersByTimeAsync(Number(step.split(' ')[1]) * 60_000)
        }
        await vi.advanceTimersByTimeAsync(0)
    }
    watch.dispose()
    return { checks, outcomes }
}

describe('get-started card', () => {
    it.each([
        {
            shellAccess: 'yes',
            canSendMessages: true,
            message: true,
            github: true,
            expected: ['run_hog_setup', 'connect_github', 'copy_snippet'],
        },
        {
            shellAccess: 'yes',
            canSendMessages: false,
            message: true,
            github: true,
            expected: ['copy_hog_prompt', 'connect_github', 'copy_snippet'],
        },
        {
            shellAccess: 'yes',
            canSendMessages: true,
            message: false,
            github: true,
            expected: ['copy_hog_prompt', 'connect_github', 'copy_snippet'],
        },
        {
            shellAccess: 'maybe',
            canSendMessages: true,
            message: true,
            github: true,
            expected: ['copy_hog_prompt', 'connect_github', 'copy_snippet'],
        },
        {
            shellAccess: 'no',
            canSendMessages: true,
            message: true,
            github: true,
            expected: ['connect_github', 'copy_snippet', 'copy_hog_prompt'],
        },
        {
            shellAccess: 'no',
            canSendMessages: true,
            message: true,
            github: false,
            expected: ['copy_snippet', 'copy_hog_prompt'],
        },
    ] as const)(
        'shows $expected for shell access $shellAccess, a host that sends messages: $canSendMessages, a setup message: $message and a GitHub link: $github',
        ({ shellAccess, canSendMessages, message, github, expected }) => {
            expect(
                cardActions(
                    {
                        shell_access: shellAccess,
                        github_connect_url: github ? 'https://us.posthog.com/integrations/connect/github/' : null,
                        hog_setup_message: message ? 'Run `hog setup` to add PostHog to this app.' : undefined,
                    },
                    { canSendMessages }
                )
            ).toEqual(expected)
        }
    )

    it.each([
        { host: 'a host that takes the message', app: { sendMessage: () => Promise.resolve({}) }, expected: true },
        {
            host: 'a host that refuses the message',
            app: { sendMessage: () => Promise.resolve({ isError: true }) },
            expected: false,
        },
        {
            host: 'a host that never answers',
            app: { sendMessage: () => Promise.reject(new Error('Request timed out')) },
            expected: false,
        },
    ])('reports a message sent to $host as sent: $expected', async ({ app, expected }) => {
        expect(await sendToChat(app, 'Run `hog setup` to add PostHog to this app.')).toBe(expected)
    })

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

    describe('watching for the first event', () => {
        beforeEach(() => {
            vi.useFakeTimers()
        })

        afterEach(() => {
            vi.useRealTimers()
        })

        it.each<{ case: string; builtMinutesAgo?: number; steps: WatchStep[]; checks: number; outcomes: string[] }>([
            {
                case: 'a card shown 2 minutes after the server built it, before any time passes',
                builtMinutesAgo: 2,
                steps: [],
                checks: 1,
                outcomes: [],
            },
            {
                case: 'a card shown 25 minutes after the server built it',
                builtMinutesAgo: 25,
                steps: ['wait 10 min'],
                checks: 5,
                outcomes: ['stopped: time_limit'],
            },
            {
                case: 'a card shown after its check window',
                builtMinutesAgo: 40,
                steps: ['wait 5 min'],
                checks: 1,
                outcomes: [],
            },
            {
                case: 'a tab hidden past the check window, shown after the first event',
                steps: ['hide', 'wait 60 min', 'first event arrives', 'show'],
                checks: 1,
                outcomes: ['first event, after waiting: false'],
            },
            {
                case: 'a tab hidden past the check window, shown before the first event',
                steps: ['hide', 'wait 60 min', 'show', 'wait 2 min', 'first event arrives', 'wait 1 min'],
                checks: 4,
                outcomes: ['first event, after waiting: true'],
            },
            {
                case: 'a tab shown again within a minute of its last check, after the first event',
                steps: ['wait 1.5 min', 'hide', 'first event arrives', 'show'],
                checks: 2,
                outcomes: ['first event, after waiting: true'],
            },
            {
                case: 'a tab shown again while a check waits for its answer',
                steps: ['server stalls', 'wait 1 min', 'hide', 'show', 'server answers'],
                checks: 1,
                outcomes: [],
            },
            {
                case: 'a tab hidden after its window ran out, before the card stopped',
                builtMinutesAgo: 0.5,
                steps: ['wait 29.75 min', 'hide', 'first event arrives', 'wait 5 min', 'show'],
                checks: 30,
                outcomes: ['stopped: time_limit', 'first event, after waiting: true'],
            },
            {
                case: 'a visible tab past the check window, shown again after the first event',
                steps: ['wait 30 min', 'hide', 'first event arrives', 'wait 5 min', 'show'],
                checks: 30,
                outcomes: ['stopped: time_limit', 'first event, after waiting: true'],
            },
            {
                case: 'a visible tab past the check window, shown again within a minute of its last check',
                steps: ['wait 30 min', 'hide', 'wait 1 min', 'show', 'hide', 'first event arrives', 'show'],
                checks: 31,
                outcomes: ['stopped: time_limit', 'first event, after waiting: true'],
            },
            {
                case: 'a visible tab past the check window, shown again after the chat switched project',
                steps: ['wait 30 min', 'chat switches project', 'hide', 'wait 2 min', 'show'],
                checks: 30,
                outcomes: ['stopped: time_limit'],
            },
            {
                case: 'a click on Check again after the check window',
                steps: ['wait 30 min', 'first event arrives', 'check again'],
                checks: 30,
                outcomes: ['stopped: time_limit', 'first event, after waiting: true'],
            },
            {
                case: 'a click on Check again after the chat switched project and back',
                steps: ['chat switches project', 'wait 1 min', 'chat switches back', 'check again'],
                checks: 2,
                outcomes: ['stopped: other_project', 'back on the project'],
            },
            {
                case: 'a click on Check again while the chat stays on another project',
                steps: ['chat switches project', 'wait 1 min', 'check again'],
                checks: 2,
                outcomes: ['stopped: other_project', 'stopped: other_project'],
            },
        ])('checks for $case', async ({ builtMinutesAgo, steps, checks, outcomes }) => {
            expect(await watchCard(steps, builtMinutesAgo)).toEqual({ checks, outcomes })
        })
    })
})
