import { isAppReloadBlocked } from '@/lib/appReload'

import { BUDGETS, BudgetExceededError, resetBudgets } from './budget'
import { apiJson, apiStream, NotSignedInError, scopedPath, setAuthProvider } from './client'
import { resetServerClock, serverOffsetMs } from './serverClock'
import { readSse } from './sse'
import { createTask, sendTaskRunCommand, startTaskRun } from './tasks'
import { REQUEST_TIMEOUT_MS, RequestTimeoutError, TransportError } from './transport'

jest.mock('expo/fetch', () => ({ fetch: jest.fn() }))

const LINKED_SCOPE = { host: 'https://app.example.com', projectId: 7 }

describe('api client send path', () => {
    let fetchMock: jest.Mock

    beforeEach(() => {
        resetBudgets()
        resetServerClock()
        setAuthProvider({
            getAuth: () => ({ host: 'https://app.example.com', accessToken: 'token', projectId: 2, session: 1 }),
            refreshAccessToken: async () => null,
        })
        fetchMock = jest.fn(async () => ({
            ok: true,
            status: 200,
            headers: { get: (name: string) => (name === 'Date' ? 'Wed, 14 Oct 2026 12:00:30 GMT' : null) },
            text: async () => '{}',
        }))
        globalThis.fetch = fetchMock as unknown as typeof fetch
    })

    afterEach(() => {
        jest.useRealTimers()
        setAuthProvider(null)
    })

    test('sends every task action to the given project, identified as mobile', async () => {
        await createTask(LINKED_SCOPE, {
            title: '',
            description: 'Example',
            origin_product: 'posthog_ai',
            initial_permission_mode: 'default',
            pending_user_message: 'Example',
        })
        await startTaskRun(LINKED_SCOPE, 'task-1', {
            mode: 'interactive',
            pending_user_message: 'Continue',
            resume_from_run_id: 'run-1',
        })
        await sendTaskRunCommand(
            LINKED_SCOPE,
            'task-1',
            'run-1',
            { method: 'user_message', params: { content: 'Continue' } },
            { id: 'message-1' }
        )
        await sendTaskRunCommand(
            LINKED_SCOPE,
            'task-1',
            'run-1',
            { method: 'permission_response', params: { requestId: 'question-1', optionId: 'allow' } },
            { id: 'answer-1' }
        )
        expect(fetchMock).toHaveBeenCalledTimes(4)
        for (const [url, init] of fetchMock.mock.calls) {
            expect(url).toMatch(/^https:\/\/app\.example\.com\/api\/projects\/7\//)
            expect(init).toEqual(
                expect.objectContaining({
                    method: 'POST',
                    headers: expect.objectContaining({ 'X-PostHog-Client-Platform': 'mobile' }),
                })
            )
        }
    })

    test.each<[string, Parameters<typeof scopedPath>[0], string | (new () => Error)]>([
        ['another project on the same host', LINKED_SCOPE, '/api/projects/7/signals/reports/'],
        [
            'the same host with a trailing slash',
            { host: 'https://app.example.com/', projectId: 2 },
            '/api/projects/2/signals/reports/',
        ],
        ['another host', { host: 'https://eu.example.com', projectId: 2 }, Error],
        ['no project', null, NotSignedInError],
    ])('scopes a path to %s', (_, scope, expected) => {
        if (typeof expected === 'string') {
            expect(scopedPath(scope, 'signals/reports/')).toBe(expected)
        } else {
            expect(() => scopedPath(scope, 'signals/reports/')).toThrow(expected)
        }
    })

    test('keeps the server clock offset from the Date header', async () => {
        jest.useFakeTimers({ now: Date.parse('2026-10-14T12:00:00Z') })

        await apiJson('/api/projects/2/insights/1/')

        expect(serverOffsetMs()).toBe(30_000)
    })

    test.each([false, true])('blocks an app reload until a pending request settles, failure=%s', async (failure) => {
        let finish!: (response: unknown) => void
        let fail!: (error: Error) => void
        fetchMock.mockImplementationOnce(
            () =>
                new Promise((resolve, reject) => {
                    finish = resolve
                    fail = reject
                })
        )
        const request = apiJson('/api/projects/2/tasks/task-1/', { method: 'PATCH', json: { archived: true } })
        expect(isAppReloadBlocked()).toBe(true)

        if (failure) {
            fail(new Error('Offline'))
            await expect(request).rejects.toBeInstanceOf(TransportError)
        } else {
            finish({ ok: true, status: 200, text: async () => '{}' })
            await request
        }
        expect(isAppReloadBlocked()).toBe(false)
    })

    test.each(['headers', 'body', 'refresh'])('bounds a hung %s without retrying a write', async (stage) => {
        jest.useFakeTimers()
        let finishRefresh!: (token: string) => void
        if (stage === 'headers') {
            fetchMock.mockImplementation(() => new Promise(() => undefined))
        } else {
            fetchMock.mockResolvedValue({
                ok: stage !== 'refresh',
                status: stage === 'refresh' ? 401 : 200,
                text: () => new Promise(() => undefined),
            })
        }
        setAuthProvider({
            getAuth: () => ({ host: 'https://app.example.com', accessToken: 'token', projectId: 2, session: 1 }),
            refreshAccessToken: () =>
                new Promise((resolve) => {
                    finishRefresh = resolve
                }),
        })
        const request = apiJson('/api/projects/2/tasks/task-1/', { method: 'PATCH', json: { archived: true } })
        const assertion = expect(request).rejects.toBeInstanceOf(RequestTimeoutError)
        await jest.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS)
        await assertion
        expect(isAppReloadBlocked()).toBe(false)
        expect(fetchMock.mock.calls[0]?.[1].signal.aborted).toBe(true)
        if (stage === 'refresh') {
            finishRefresh('rotated')
            await jest.advanceTimersByTimeAsync(0)
        }
        expect(fetchMock).toHaveBeenCalledTimes(1)
        expect(jest.getTimerCount()).toBe(0)
    })

    test.each(['before', 'headers', 'refresh'])('cancels %s without sending a late retry', async (stage) => {
        jest.useFakeTimers()
        let finishRefresh!: (token: string) => void
        let markRefreshStarted!: () => void
        const refreshStarted = new Promise<void>((resolve) => {
            markRefreshStarted = resolve
        })
        const refreshed = new Promise<string>((resolve) => {
            finishRefresh = resolve
        })
        fetchMock.mockImplementation(() =>
            stage === 'refresh' ? Promise.resolve({ status: 401 }) : new Promise(() => undefined)
        )
        setAuthProvider({
            getAuth: () => ({ host: 'https://app.example.com', accessToken: 'token', projectId: 2, session: 1 }),
            refreshAccessToken: () => {
                markRefreshStarted()
                return refreshed
            },
        })
        const controller = new AbortController()
        if (stage === 'before') {
            controller.abort()
        }
        const request = apiJson('/api/projects/2/tasks/task-1/', { signal: controller.signal })
        const assertion = expect(request).rejects.toMatchObject({ name: 'AbortError' })
        if (stage === 'refresh') {
            await refreshStarted
        }
        controller.abort()
        await assertion
        if (stage === 'refresh') {
            finishRefresh('rotated')
            await refreshed
            await jest.advanceTimersByTimeAsync(0)
        }
        expect(fetchMock).toHaveBeenCalledTimes(stage === 'before' ? 0 : 1)
        expect(isAppReloadBlocked()).toBe(false)
    })

    test.each(['fetch', 'native fetch', 'body', 'serialization'])(
        'classifies %s failures without relabeling serialization errors',
        async (stage) => {
            const failure = new TypeError('Example failure')
            if (stage === 'native fetch') {
                fetchMock.mockRejectedValue(new Error('Example native failure'))
            }
            if (stage === 'fetch') {
                fetchMock.mockRejectedValue(failure)
            }
            if (stage === 'body') {
                fetchMock.mockResolvedValue({
                    ok: true,
                    status: 200,
                    text: async () => {
                        throw failure
                    },
                })
            }
            const json =
                stage === 'serialization'
                    ? {
                          toJSON: () => {
                              throw failure
                          },
                      }
                    : {}
            await expect(apiJson('/api/projects/2/tasks/task-1/', { method: 'POST', json })).rejects.toBeInstanceOf(
                stage === 'serialization' ? TypeError : TransportError
            )
            expect(fetchMock).toHaveBeenCalledTimes(stage === 'serialization' ? 0 : 1)
        }
    )

    test('keeps a live stream open past an ordinary request deadline', async () => {
        jest.useFakeTimers()
        const { fetch: streamFetch } = jest.requireMock('expo/fetch') as { fetch: jest.Mock }
        let open!: (response: unknown) => void
        streamFetch.mockImplementationOnce(
            () =>
                new Promise((resolve) => {
                    open = resolve
                })
        )
        const request = apiStream('/api/projects/2/tasks/task-1/runs/run-1/stream/')
        await jest.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS * 2)
        const signal = streamFetch.mock.calls.at(-1)?.[1].signal as AbortSignal | undefined
        expect(signal?.aborted ?? false).toBe(false)
        open({ ok: true, status: 200 })
        await expect(request).resolves.toMatchObject({ status: 200 })
    })

    test.each(['completed', 'aborted', 'open failed', 'reader failed'] as const)(
        'detaches stream abort handlers when the stream %s',
        async (outcome) => {
            const { fetch: streamFetch } = jest.requireMock('expo/fetch') as { fetch: jest.Mock }
            const caller = new AbortController()
            if (outcome === 'open failed') {
                streamFetch.mockRejectedValueOnce(new Error('Network error'))
                await expect(apiStream('/stream/', { signal: caller.signal })).rejects.toBeInstanceOf(TransportError)
            } else {
                streamFetch.mockResolvedValueOnce(
                    new Response(outcome === 'reader failed' ? null : 'data: example\n\n')
                )
                const stream = await apiStream('/stream/', { signal: caller.signal })
                if (outcome === 'completed') {
                    await readSse(stream, () => undefined)
                } else if (outcome === 'reader failed') {
                    await expect(readSse(stream, () => undefined)).rejects.toThrow('Streaming is not supported')
                }
            }
            const signal = streamFetch.mock.calls.at(-1)?.[1].signal as AbortSignal
            caller.abort()
            expect(signal.aborted).toBe(outcome === 'aborted')
        }
    )

    test.each(['starts after its session ended', 'answers after the session changed'] as const)(
        'a request that %s never resolves into its caller',
        async (scenario) => {
            // The client keeps which sessions ended, so this test takes a fresh copy of it.
            let client!: typeof import('./client')
            jest.isolateModules(() => {
                client = require('./client')
            })
            let session = 1
            client.setAuthProvider({
                getAuth: () => ({ host: 'https://app.example.com', accessToken: 'token', projectId: 2, session }),
                refreshAccessToken: async () => null,
            })
            let respond: () => void = () => undefined
            fetchMock.mockImplementationOnce(
                () =>
                    new Promise((resolve) => {
                        respond = () => resolve({ ok: true, status: 200, headers: undefined, text: async () => '{}' })
                    })
            )
            if (scenario === 'starts after its session ended') {
                await client.endSessionRequests()
            }

            const request = client.apiJson('/api/users/@me/')
            session = 2
            respond()

            await expect(request).rejects.toBeInstanceOf(client.SessionEndedError)
            expect(fetchMock).toHaveBeenCalledTimes(scenario === 'starts after its session ended' ? 0 : 1)
        }
    )

    test('sends nothing once a budget family has used its minute of tokens', async () => {
        const perMinute = BUDGETS.insights[0]?.capacity ?? 0
        for (let index = 0; index < perMinute; index += 1) {
            await apiJson('/api/projects/2/insights/1/')
        }

        await expect(apiJson('/api/projects/2/insights/1/')).rejects.toBeInstanceOf(BudgetExceededError)
        expect(fetchMock).toHaveBeenCalledTimes(perMinute)
        await expect(apiJson('/api/projects/2/dashboards/1/')).resolves.toEqual({})
    })
})
