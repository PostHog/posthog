import type { WidgetFrameApi } from 'products/notebooks/frontend/generated/api.schemas'

import {
    NOTEBOOK_FRAME_KEY_PREFIX,
    createWidgetHostMessageRouter,
    readWidgetFrame,
    updateCanvasSession,
} from './widgetArtifactBridge'
import type { NotebookCanvasSession } from './widgetFrameSession'

const frame: WidgetFrameApi = {
    name: 'pandas_df',
    runId: '00000000-0000-0000-0000-000000000001',
    columns: [{ name: 'lat', type: 'float64' }],
    rows: [[51.5]],
    totalRowCount: 1,
    includedRowCount: 1,
    offset: 0,
    nextOffset: null,
    truncated: false,
}

describe('widgetArtifactBridge', () => {
    it('accepts bounded chart appearance only for an editable app draft', () => {
        const changes: unknown[] = []
        const setting = {
            id: 'weekly',
            title: 'Weekly activity',
            color: 'blue' as const,
            number_format: 'compact' as const,
            show_legend: true,
        }
        const session: NotebookCanvasSession = {
            inputs: [],
            frames: {},
            chartSettings: [],
            changeInput: jest.fn(),
            refreshState: { auto: false, busy: false, dirty: false, failed: false },
            apply: jest.fn(),
            setAuto: jest.fn(),
            setLegacyControls: jest.fn(),
        }
        const command = { key: '__posthog_notebook_chart__:weekly', value: setting }
        expect(() => updateCanvasSession(session, command)).toThrow('app builder')
        session.changeChart = (value) => changes.push(value)
        for (const patch of [
            { id: 'different' },
            { title: 'x'.repeat(257) },
            { title: 'Invalid\0title' },
            { color: 'url(https://example.com)' },
            { number_format: 'code' },
            { show_legend: 'true' },
        ]) {
            expect(() => updateCanvasSession(session, { ...command, value: { ...setting, ...patch } })).toThrow(
                'Invalid chart'
            )
        }
        updateCanvasSession(session, command)
        expect(changes).toEqual([setting])
        session.chartSettings = Array.from({ length: 64 }, (_, i) => ({ ...setting, id: String(i) }))
        expect(() => updateCanvasSession(session, command)).toThrow('64 charts')
        session.chartSettings[0] = setting
        updateCanvasSession(session, { ...command, value: { ...setting, title: 'Updated' } })
        expect(changes[1]).toEqual({ ...setting, title: 'Updated' })
    })

    it('applies only valid changes to a published viewer input and rejects other storage keys', async () => {
        const changes: unknown[] = []
        const replies: Record<string, unknown>[] = []
        const session: NotebookCanvasSession = {
            inputs: [
                { name: 'weeks', label: 'Weeks', type: 'number', kind: 'slider', value: 2, min: 1, max: 6 },
                {
                    name: 'region',
                    label: 'Region',
                    type: 'string',
                    kind: 'query_select',
                    value: 'old',
                    options: ['North'],
                },
                {
                    name: 'regions',
                    label: 'Regions',
                    type: 'list',
                    kind: 'query_select',
                    value: ['old'],
                    options: ['North'],
                },
            ],
            frames: {},
            refreshState: { auto: false, busy: false, dirty: true, failed: false },
            apply: () => changes.push('apply'),
            setAuto: (value) => changes.push(['auto', value]),
            setLegacyControls: jest.fn(),
            changeInput: (name, value) => changes.push([name, value]),
        }
        const router = createWidgetHostMessageRouter(
            (message) => replies.push(message),
            () => ({
                onCanvasCommand: (payload) => updateCanvasSession(session, payload),
                onDataRequest: () => {
                    throw new Error('Unexpected dataframe read')
                },
            })
        )
        for (const [key, value] of [
            ['__posthog_notebook_input__:weeks', 3],
            ['__posthog_notebook_input__:weeks', 2],
            ['__posthog_notebook_input__:weeks', 9],
            ['__posthog_notebook_input__:weeks', '3'],
            ['__posthog_notebook_input__:private', 3],
            ['other-storage', 3],
            ['__posthog_notebook_refresh__:auto', false],
            ['__posthog_notebook_refresh__:apply', true],
            ['__posthog_notebook_refresh__:auto', 'true'],
            ['__posthog_notebook_refresh__:apply', false],
            ['__posthog_notebook_input__:region', 'South'],
            ['__posthog_notebook_input__:region', 'North'],
            ['__posthog_notebook_input__:region', null],
            ['__posthog_notebook_input__:regions', ['South']],
            ['__posthog_notebook_input__:regions', ['North']],
            ['__posthog_notebook_input__:regions', []],
        ]) {
            await router.route({
                channel: 'posthog-canvas',
                type: 'data-request',
                id: String(replies.length),
                method: 'stateSet',
                payload: { key, value },
            })
        }
        expect(changes).toEqual([
            ['weeks', 3],
            ['weeks', 2],
            ['auto', false],
            'apply',
            ['region', 'North'],
            ['region', null],
            ['regions', ['North']],
            ['regions', []],
        ])
        expect(replies.map((reply) => reply.ok)).toEqual([
            true,
            true,
            false,
            false,
            false,
            false,
            true,
            true,
            false,
            false,
            false,
            true,
            true,
            false,
            true,
            true,
        ])
        router.dispose()
    })
    it('serves bounded pages for dataframes allowed by the widget version', async () => {
        const loadFrame = jest.fn().mockResolvedValue(frame)
        const signal = new AbortController().signal

        await expect(
            readWidgetFrame(
                ['pandas_df'],
                loadFrame,
                {
                    key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:10:250`,
                },
                signal
            )
        ).resolves.toBe(frame)
        expect(loadFrame).toHaveBeenCalledWith('pandas_df', 10, 250, signal)
        await expect(
            readWidgetFrame(
                ['pandas_df'],
                loadFrame,
                {
                    key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:5000`,
                },
                signal
            )
        ).resolves.toBe(frame)
        expect(loadFrame).toHaveBeenLastCalledWith('pandas_df', 0, 500, signal)
        await expect(
            readWidgetFrame(
                ['pandas_df'],
                loadFrame,
                {
                    key: `${NOTEBOOK_FRAME_KEY_PREFIX}private_df:0:100`,
                },
                signal
            )
        ).rejects.toThrow('not available')
    })

    it('rejects invalid page sizes', async () => {
        const signal = new AbortController().signal
        await expect(
            readWidgetFrame(
                ['pandas_df'],
                jest.fn(),
                {
                    key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:0`,
                },
                signal
            )
        ).rejects.toThrow('page is invalid')
    })

    it('rejects Canvas methods other than the frame shim', async () => {
        const responses: Record<string, unknown>[] = []
        const { route } = createWidgetHostMessageRouter(
            (message) => responses.push(message),
            () => ({ onDataRequest: jest.fn() })
        )

        await route({ channel: 'posthog-canvas', type: 'data-request', id: '1', method: 'query', payload: {} })

        expect(responses[0]).toMatchObject({ id: '1', ok: false })
    })

    it('passes a bounded runtime error to the host', async () => {
        const onError = jest.fn()
        const { route } = createWidgetHostMessageRouter(jest.fn(), () => ({ onDataRequest: jest.fn(), onError }))

        await route({ channel: 'posthog-canvas', type: 'error', message: 'x'.repeat(1_000) })

        expect(onError).toHaveBeenCalledWith('x'.repeat(500))
    })

    it('caps the total work one artifact can request', async () => {
        const responses: Record<string, unknown>[] = []
        const onDataRequest = jest.fn().mockResolvedValue(frame)
        const onExhausted = jest.fn()
        const { route } = createWidgetHostMessageRouter(
            (message) => responses.push(message),
            () => ({ onDataRequest }),
            onExhausted
        )

        for (let index = 0; index < 201; index++) {
            await route({
                channel: 'posthog-canvas',
                type: 'data-request',
                id: String(index),
                method: 'stateGet',
                payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
            })
        }

        expect(onDataRequest).toHaveBeenCalledTimes(200)
        expect(responses).toHaveLength(200)
        expect(onExhausted).toHaveBeenCalledTimes(1)
    })

    it('keeps long-lived input writes and renewable reads on the same connection', async () => {
        jest.useFakeTimers()
        try {
            const post = jest.fn()
            const onSetInput = jest.fn()
            const { route } = createWidgetHostMessageRouter(post, () => ({
                live: true,
                onSetInput,
                onDataRequest: () => frame,
            }))
            const request = (method: string, key: string): Promise<void> =>
                route({ channel: 'posthog-canvas', type: 'data-request', id: '1', method, payload: { key, value: 10 } })
            for (let second = 0; second < 4; second++) {
                for (let i = 0; i < 60; i++) {
                    await request('stateSet', '__posthog_notebook_input__:limit')
                    await request('stateGet', NOTEBOOK_FRAME_KEY_PREFIX + 'pandas_df')
                }
                jest.advanceTimersByTime(1_000)
            }
            expect(onSetInput).toHaveBeenCalledTimes(240)
            expect(post).toHaveBeenLastCalledWith(expect.objectContaining({ ok: false }))
            jest.advanceTimersByTime(60_000)
            await request('stateGet', NOTEBOOK_FRAME_KEY_PREFIX + 'pandas_df')
            expect(post).toHaveBeenLastCalledWith(expect.objectContaining({ ok: true, result: frame }))
        } finally {
            jest.useRealTimers()
        }
    })

    it('counts rejected requests toward the artifact limit', async () => {
        const responses: Record<string, unknown>[] = []
        const onDataRequest = jest.fn()
        const onExhausted = jest.fn()
        const { route } = createWidgetHostMessageRouter(
            (message) => responses.push(message),
            () => ({ onDataRequest }),
            onExhausted
        )

        for (let index = 0; index < 201; index++) {
            await route({
                channel: 'posthog-canvas',
                type: 'data-request',
                id: String(index),
                method: 'query',
                payload: {},
            })
        }

        expect(onDataRequest).not.toHaveBeenCalled()
        expect(responses).toHaveLength(200)
        expect(onExhausted).toHaveBeenCalledTimes(1)
    })

    it('bounds requests that never finish', async () => {
        jest.useFakeTimers()
        const responses: Record<string, unknown>[] = []
        const { route } = createWidgetHostMessageRouter(
            (message) => responses.push(message),
            () => ({
                onDataRequest: (_method, _payload, signal) =>
                    new Promise((_, reject) => {
                        signal.addEventListener('abort', () => reject(new Error('Request aborted')))
                    }),
            })
        )

        const routing = route({
            channel: 'posthog-canvas',
            type: 'data-request',
            id: '1',
            method: 'stateGet',
            payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
        })
        await jest.advanceTimersByTimeAsync(30_000)
        await routing

        expect(responses[0]).toMatchObject({ id: '1', ok: false, error: 'Widget data request timed out' })
        jest.useRealTimers()
    })

    it('releases request capacity when an aborted callback never settles', async () => {
        jest.useFakeTimers()
        const responses: Record<string, unknown>[] = []
        let requestCount = 0
        const { route } = createWidgetHostMessageRouter(
            (message) => responses.push(message),
            () => ({
                onDataRequest: () => {
                    requestCount += 1
                    return requestCount <= 8 ? new Promise(() => undefined) : Promise.resolve(frame)
                },
            })
        )
        const stalled = Array.from({ length: 8 }, (_, index) =>
            route({
                channel: 'posthog-canvas',
                type: 'data-request',
                id: `stalled-${index}`,
                method: 'stateGet',
                payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
            })
        )

        await jest.advanceTimersByTimeAsync(30_000)
        await Promise.all(stalled)
        await route({
            channel: 'posthog-canvas',
            type: 'data-request',
            id: 'next',
            method: 'stateGet',
            payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
        })

        expect(responses).toHaveLength(9)
        expect(responses.at(-1)).toEqual(expect.objectContaining({ id: 'next', ok: true, result: frame }))
        jest.useRealTimers()
    })

    it('aborts active requests when disposed', async () => {
        let requestSignal: AbortSignal | undefined
        const { route, dispose } = createWidgetHostMessageRouter(jest.fn(), () => ({
            onDataRequest: (_method, _payload, signal) => {
                requestSignal = signal
                return new Promise(() => undefined)
            },
        }))
        const routing = route({
            channel: 'posthog-canvas',
            type: 'data-request',
            id: '1',
            method: 'stateGet',
            payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
        })
        await Promise.resolve()

        dispose()
        await routing

        expect(requestSignal?.aborted).toBe(true)
    })
})
