import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import type { WidgetFrameApi } from 'products/notebooks/frontend/generated/api.schemas'

import { NotebookWidgetInputFrame } from './NotebookWidgetInputFrame'
import { NOTEBOOK_FRAME_KEY_PREFIX } from './widgetArtifactBridge'
import { WidgetArtifactFrame } from './WidgetArtifactFrame'

class TestMessagePort {
    close = jest.fn()
    postMessage = jest.fn()
    addEventListener = jest.fn()
    removeEventListener = jest.fn()
    start = jest.fn()
}

const nativeMessageChannel = globalThis.MessageChannel

function sendNotebookPort(iframe: HTMLIFrameElement, port: TestMessagePort): void {
    window.dispatchEvent(
        new MessageEvent('message', {
            data: { channel: 'posthog-canvas', type: 'notebook-connect' },
            source: iframe.contentWindow,
            ports: [port as unknown as MessagePort],
        })
    )
}

describe('WidgetArtifactFrame', () => {
    beforeEach(() => {
        initKeaTests()
        jest.useFakeTimers()
        jest.spyOn(HTMLIFrameElement.prototype, 'contentWindow', 'get').mockReturnValue(window)
    })

    afterEach(() => {
        cleanup()
        jest.runOnlyPendingTimers()
        jest.useRealTimers()
        jest.restoreAllMocks()
        Object.defineProperty(globalThis, 'MessageChannel', {
            configurable: true,
            value: nativeMessageChannel,
            writable: true,
        })
    })

    it('accepts the trusted bootstrap port once and closes it on unmount', () => {
        const port = new TestMessagePort()
        const { unmount } = render(
            <WidgetArtifactFrame
                artifactUrl="https://example.com/globe.html"
                allowedFrames={[]}
                onReadFrame={jest.fn()}
            />
        )
        const iframe = screen.getByTitle('Widget') as HTMLIFrameElement
        expect(iframe).toHaveAttribute('src', 'https://example.com/globe.html?sandbox=allow-pointer-lock#theme=light')
        expect(iframe).toHaveAttribute('sandbox', 'allow-scripts allow-pointer-lock')
        expect(iframe).not.toHaveAttribute('srcdoc')
        sendNotebookPort(iframe, port)

        expect(port.start).toHaveBeenCalledTimes(1)
        unmount()
        expect(port.close).toHaveBeenCalledTimes(1)
    })

    it('keeps the document, sends only changed slots and confines canvas edits to the viewer', async () => {
        const props = {
            artifactUrl: 'https://example.com/app.html',
            allowedFrames: ['sales', 'counts'],
            onConfirmInput: jest.fn(),
            onSetInput: jest.fn(),
            onReadFrame: jest.fn(),
            onError: jest.fn(),
        }
        const session = {
            inputs: [{ name: 'weeks', value: 2, type: 'number' as const, label: 'Weeks' }],
            changeInput: jest.fn(),
            frames: { sales: 'first', counts: 'constant' },
            refreshState: { auto: true, busy: false, dirty: false, failed: false },
            apply: jest.fn(),
            setAuto: jest.fn(),
            setLegacyControls: jest.fn(),
        }
        const port = new TestMessagePort()
        const updates: unknown[] = []
        port.postMessage.mockImplementation((message) => {
            if (message.type === 'notebook-update') {
                updates.push([message.frames, message.refreshState])
            }
        })
        const { rerender } = render(<WidgetArtifactFrame {...props} canvas={session} />)
        const original = screen.getByTitle('Widget') as HTMLIFrameElement
        sendNotebookPort(original, port)
        expect(props.onError).not.toHaveBeenCalled()
        expect(session.setLegacyControls).toHaveBeenCalledWith(true)
        await port.addEventListener.mock.calls[0][1]({
            data: {
                channel: 'posthog-canvas',
                type: 'data-request',
                method: 'stateSet',
                id: 'change',
                payload: { key: '__posthog_notebook_input__:weeks', value: 4 },
            },
        })
        expect(session.changeInput).toHaveBeenCalledWith('weeks', 4)
        expect(props.onSetInput).not.toHaveBeenCalled()
        expect(props.onConfirmInput).not.toHaveBeenCalled()
        const changed = { ...session, frames: { sales: 'second', counts: 'constant' } }
        rerender(<WidgetArtifactFrame {...props} canvas={changed} />)
        rerender(<WidgetArtifactFrame {...props} canvas={{ ...changed }} />)
        expect(screen.getByTitle('Widget')).toBe(original)
        const busy = { ...session.refreshState, busy: true }
        rerender(<WidgetArtifactFrame {...props} canvas={{ ...changed, refreshState: busy }} />)
        expect(updates).toEqual([
            [[], session.refreshState],
            [['sales'], undefined],
            [[], busy],
        ])

        props.onReadFrame.mockResolvedValue({ name: 'sales', rows: [], columns: [], nextOffset: null })
        rerender(<WidgetArtifactFrame {...props} canvas={{ ...changed, pendingFrames: ['sales'] }} />)
        const request = port.addEventListener.mock.calls[0][1]({
            data: {
                channel: 'posthog-canvas',
                type: 'data-request',
                method: 'stateGet',
                id: 'pending-sales',
                payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}sales:0:100` },
            },
        })
        expect(props.onReadFrame).not.toHaveBeenCalled()
        await act(async () => {
            jest.advanceTimersByTime(31000)
        })
        expect(port.postMessage.mock.calls.some(([message]) => message.id === 'pending-sales')).toBe(false)
        rerender(<WidgetArtifactFrame {...props} canvas={{ ...changed, pendingFrames: [] }} />)
        await request
        expect(props.onReadFrame).toHaveBeenCalledWith('sales', 0, 100, undefined, expect.any(AbortSignal))
        rerender(
            <WidgetArtifactFrame
                {...props}
                canvas={{ ...changed, pendingFrames: ['sales'], availableFrames: ['sales'] }}
            />
        )
        await port.addEventListener.mock.calls[0][1]({
            data: {
                channel: 'posthog-canvas',
                type: 'data-request',
                method: 'stateGet',
                id: 'cached-sales',
                payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}sales:0:100` },
            },
        })
        expect(port.postMessage).toHaveBeenCalledWith(expect.objectContaining({ id: 'cached-sales', ok: true }))
    })

    it('pins concurrent pages for one dataframe to the first resolved run', async () => {
        const firstFrame: WidgetFrameApi = {
            name: 'pandas_df',
            runId: '00000000-0000-0000-0000-000000000001',
            columns: [],
            rows: [],
            totalRowCount: 200,
            includedRowCount: 100,
            offset: 0,
            nextOffset: 100,
            truncated: true,
        }
        let resolveFirstFrame: (frame: WidgetFrameApi) => void = () => undefined
        const pendingFirstFrame = new Promise<WidgetFrameApi>((resolve) => {
            resolveFirstFrame = resolve
        })
        const onReadFrame = jest
            .fn()
            .mockImplementationOnce(() => pendingFirstFrame)
            .mockResolvedValue({ ...firstFrame, offset: 100, nextOffset: null, truncated: false })
        const port = new TestMessagePort()
        render(
            <WidgetArtifactFrame
                artifactUrl="https://example.com/globe.html"
                allowedFrames={['pandas_df']}
                onReadFrame={onReadFrame}
            />
        )
        sendNotebookPort(screen.getByTitle('Widget') as HTMLIFrameElement, port)
        const route = port.addEventListener.mock.calls[0][1] as (event: { data: unknown }) => Promise<void>

        const firstRequest = route({
            data: {
                channel: 'posthog-canvas',
                type: 'data-request',
                id: 'first',
                method: 'stateGet',
                payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
            },
        })
        const secondRequest = route({
            data: {
                channel: 'posthog-canvas',
                type: 'data-request',
                id: 'second',
                method: 'stateGet',
                payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:100:100` },
            },
        })
        await Promise.resolve()
        await Promise.resolve()
        expect(onReadFrame).toHaveBeenCalledTimes(1)

        resolveFirstFrame(firstFrame)
        await Promise.all([firstRequest, secondRequest])

        expect(onReadFrame).toHaveBeenNthCalledWith(2, 'pandas_df', 100, 100, firstFrame.runId, expect.any(AbortSignal))
    })

    it('updates just the changed frame without reconnecting and revokes writes on the same port', async () => {
        const props = {
            artifactUrl: 'https://example.com/chart.html',
            allowedFrames: ['rows', 'coverage'],
            onReadFrame: jest.fn().mockResolvedValue({ runId: 'new-run' }),
            onStreamingChange: jest.fn(),
        }
        const setInput = jest.fn()
        const { rerender, unmount } = render(<WidgetArtifactFrame {...props} onSetInput={setInput} />)
        const iframe = screen.getByTitle('Widget') as HTMLIFrameElement
        const port = new TestMessagePort()
        sendNotebookPort(iframe, port)
        const route = (data: Record<string, unknown>): Promise<void> =>
            port.addEventListener.mock.calls[0][1]({ data: { channel: 'posthog-canvas', ...data } })
        await route({ type: 'notebook-watch', name: 'rows' })
        expect(props.onStreamingChange).toHaveBeenCalledWith(true)
        const write = {
            type: 'data-request',
            id: 'change',
            method: 'stateSet',
            payload: { key: '__posthog_notebook_input__:weeks', value: 3 },
        }
        await route(write)
        expect(setInput).toHaveBeenCalledWith('weeks', 3, expect.any(AbortSignal))
        rerender(<WidgetArtifactFrame {...props} pendingFrames={['rows']} />)
        expect(port.postMessage).toHaveBeenCalledWith({
            channel: 'posthog-canvas',
            type: 'notebook-update',
            frames: [],
            pending: ['rows'],
        })
        rerender(<WidgetArtifactFrame {...props} frameUpdates={{ rows: 1 }} />)
        expect(screen.getByTitle('Widget')).toBe(iframe)
        expect(port.postMessage).toHaveBeenCalledWith({
            channel: 'posthog-canvas',
            type: 'notebook-update',
            frames: ['rows'],
            pending: [],
        })
        await route(write)
        expect(setInput).toHaveBeenCalledTimes(1)
        expect(port.postMessage).toHaveBeenCalledWith(expect.objectContaining({ id: 'change', ok: false }))
        expect(port.close).not.toHaveBeenCalled()
        unmount()
        expect(props.onStreamingChange).toHaveBeenLastCalledWith(false)
    })

    it('requires an editor to apply the displayed value and acknowledges only a completed save', async () => {
        let finish!: () => void
        const stream = jest.fn()
        const save = jest.fn(
            () =>
                new Promise<void>((resolve) => {
                    finish = resolve
                })
        )
        render(
            <NotebookWidgetInputFrame
                artifactUrl="https://example.com/chart.html"
                allowedFrames={[]}
                onReadFrame={jest.fn()}
                inputs={[{ name: 'weeks', value: 1, type: 'number' }]}
                onSetInput={save}
                onStreamingChange={stream}
            />
        )
        const port = new TestMessagePort()
        const iframe = screen.getByTitle('Widget') as HTMLIFrameElement
        sendNotebookPort(iframe, port)
        const propose = (id: string, value: number): Promise<void> =>
            port.addEventListener.mock.calls[0][1]({
                data: {
                    channel: 'posthog-canvas',
                    type: 'data-request',
                    method: 'stateSet',
                    id,
                    payload: { key: '__posthog_notebook_input__:weeks', value },
                },
            })
        let request!: Promise<void>
        await act(async () => {
            request = propose('first', 2)
        })
        expect(screen.getByText('2')).toBeInTheDocument()
        expect(stream).not.toHaveBeenCalled()
        await act(async () => {
            await propose('another', 5)
            jest.advanceTimersByTime(180_000)
        })
        expect(port.postMessage).toHaveBeenCalledWith(expect.objectContaining({ id: 'another', ok: false }))
        expect(screen.getByText('2')).toBeInTheDocument()
        expect(port.postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ id: 'first' }))
        fireEvent.click(screen.getByText('Dismiss'))
        await act(async () => {
            await request
        })
        expect(save).not.toHaveBeenCalled()
        expect(port.postMessage).toHaveBeenCalledWith(expect.objectContaining({ id: 'first', ok: false }))
        await act(async () => {
            request = propose('next', 3)
        })
        expect(screen.getByText('3')).toBeInTheDocument()
        fireEvent.click(screen.getByText('Apply to notebook'))
        expect(save).not.toHaveBeenCalled()
        act(() => jest.advanceTimersByTime(1_000))
        await act(async () => {
            fireEvent.click(screen.getByText('Apply to notebook'))
        })
        expect(screen.getByRole('status')).toHaveTextContent('Saving weeks')
        expect(save).toHaveBeenCalledWith('weeks', 3, expect.any(AbortSignal))
        expect(port.postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ id: 'next' }))
        await act(async () => {
            finish()
            await request
        })
        expect(port.postMessage).toHaveBeenCalledWith(expect.objectContaining({ id: 'next', ok: true }))
        expect(screen.getByTitle('Widget')).toBe(iframe)
    })

    it('shows invisible characters and the length of a proposed text value', async () => {
        render(
            <NotebookWidgetInputFrame
                artifactUrl="https://example.com/chart.html"
                allowedFrames={[]}
                onReadFrame={jest.fn()}
                inputs={[{ name: 'label', value: 'North', type: 'string' }]}
                onSetInput={jest.fn()}
            />
        )
        const port = new TestMessagePort()
        sendNotebookPort(screen.getByTitle('Widget') as HTMLIFrameElement, port)
        let request!: Promise<void>
        await act(async () => {
            request = port.addEventListener.mock.calls[0][1]({
                data: {
                    channel: 'posthog-canvas',
                    type: 'data-request',
                    method: 'stateSet',
                    id: 'text',
                    payload: { key: '__posthog_notebook_input__:label', value: 'North west\u200d\u2007\u2800' },
                },
            })
        })
        expect(screen.getByText('"North\\u{20}west\\u{200D}\\u{2007}\\u{2800}"')).toBeInTheDocument()
        expect(screen.getByText('13 characters')).toBeInTheDocument()
        fireEvent.click(screen.getByText('Dismiss'))
        await act(async () => {
            await request
        })
    })

    it('a late read cannot repin the updated frame to its previous run', async () => {
        let finishOldRead!: (value: { runId: string }) => void
        const props = {
            artifactUrl: 'https://example.com/chart.html',
            allowedFrames: ['rows'],
            onReadFrame: jest
                .fn()
                .mockImplementationOnce(
                    () =>
                        new Promise((resolve) => {
                            finishOldRead = resolve
                        })
                )
                .mockResolvedValue({ runId: 'new-run' }),
        }
        const { rerender } = render(<WidgetArtifactFrame {...props} />)
        const port = new TestMessagePort()
        sendNotebookPort(screen.getByTitle('Widget') as HTMLIFrameElement, port)
        const read = (id: string, offset: number): Promise<void> =>
            port.addEventListener.mock.calls[0][1]({
                data: {
                    channel: 'posthog-canvas',
                    type: 'data-request',
                    id,
                    method: 'stateGet',
                    payload: { key: NOTEBOOK_FRAME_KEY_PREFIX + 'rows:' + offset + ':100' },
                },
            })
        const oldRead = read('old', 0)
        await Promise.resolve()
        await Promise.resolve()
        rerender(<WidgetArtifactFrame {...props} frameUpdates={{ rows: 1 }} />)
        await read('fresh', 0)
        finishOldRead({ runId: 'old-run' })
        await oldRead
        await read('next-page', 100)
        expect(props.onReadFrame).toHaveBeenLastCalledWith('rows', 100, 100, 'new-run', expect.any(AbortSignal))
    })

    it('deduplicates only in-flight requests for the same page', async () => {
        const resolvedFrame = {
            name: 'pandas_df',
            runId: '00000000-0000-0000-0000-000000000001',
            columns: [],
            rows: [],
            totalRowCount: 0,
            includedRowCount: 0,
            offset: 0,
            nextOffset: null,
            truncated: false,
        } satisfies WidgetFrameApi
        let resolveFrame: (frame: WidgetFrameApi) => void = () => undefined
        const pendingFrame = new Promise<WidgetFrameApi>((resolve) => {
            resolveFrame = resolve
        })
        const onReadFrame = jest.fn().mockReturnValueOnce(pendingFrame).mockResolvedValue(resolvedFrame)
        const port = new TestMessagePort()
        render(
            <WidgetArtifactFrame
                artifactUrl="https://example.com/globe.html"
                allowedFrames={['pandas_df']}
                onReadFrame={onReadFrame}
            />
        )
        sendNotebookPort(screen.getByTitle('Widget') as HTMLIFrameElement, port)
        const route = port.addEventListener.mock.calls[0][1] as (event: { data: unknown }) => Promise<void>
        const request = (id: string): Promise<void> =>
            route({
                data: {
                    channel: 'posthog-canvas',
                    type: 'data-request',
                    id,
                    method: 'stateGet',
                    payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
                },
            })

        const firstRequest = request('first')
        const secondRequest = request('second')
        await Promise.resolve()
        await Promise.resolve()
        expect(onReadFrame).toHaveBeenCalledTimes(1)

        resolveFrame(resolvedFrame)
        await Promise.all([firstRequest, secondRequest])
        await request('third')

        expect(onReadFrame).toHaveBeenCalledTimes(2)
    })

    it('aborts active frame reads when unmounted', async () => {
        let requestSignal: AbortSignal | undefined
        const onReadFrame = jest.fn(
            (_name: string, _offset: number, _limit: number, _runId: string | undefined, signal: AbortSignal) => {
                requestSignal = signal
                return new Promise<WidgetFrameApi>((_, reject) => {
                    signal.addEventListener('abort', () => reject(new Error('Request aborted')))
                })
            }
        )
        const port = new TestMessagePort()
        const { unmount } = render(
            <WidgetArtifactFrame
                artifactUrl="https://example.com/globe.html"
                allowedFrames={['pandas_df']}
                onReadFrame={onReadFrame}
            />
        )
        sendNotebookPort(screen.getByTitle('Widget') as HTMLIFrameElement, port)
        const route = port.addEventListener.mock.calls[0][1] as (event: { data: unknown }) => Promise<void>
        const routing = route({
            data: {
                channel: 'posthog-canvas',
                type: 'data-request',
                id: 'first',
                method: 'stateGet',
                payload: { key: `${NOTEBOOK_FRAME_KEY_PREFIX}pandas_df:0:100` },
            },
        })
        await Promise.resolve()
        await Promise.resolve()

        unmount()
        await routing

        expect(requestSignal?.aborted).toBe(true)
        expect(port.removeEventListener).toHaveBeenCalledTimes(1)
    })

    it('does not reconnect after the artifact navigates', () => {
        const onArtifactUnavailable = jest.fn()
        const initialPort = new TestMessagePort()
        const navigatedPort = new TestMessagePort()
        render(
            <WidgetArtifactFrame
                artifactUrl="https://example.com/globe.html"
                allowedFrames={[]}
                onReadFrame={jest.fn()}
                onArtifactUnavailable={onArtifactUnavailable}
            />
        )
        const iframe = screen.getByTitle('Widget') as HTMLIFrameElement
        sendNotebookPort(iframe, initialPort)
        fireEvent.load(iframe)
        fireEvent.load(iframe)
        sendNotebookPort(iframe, navigatedPort)

        expect(initialPort.close).toHaveBeenCalledTimes(1)
        expect(navigatedPort.start).not.toHaveBeenCalled()
        expect(onArtifactUnavailable).toHaveBeenCalledTimes(1)
    })

    it('does not give a parent-created bridge to artifacts without the trusted bootstrap', () => {
        const messageChannel = jest.fn()
        Object.defineProperty(globalThis, 'MessageChannel', {
            configurable: true,
            value: messageChannel,
            writable: true,
        })
        const postMessage = jest.spyOn(window, 'postMessage').mockImplementation()
        render(
            <WidgetArtifactFrame
                artifactUrl="https://example.com/globe.html"
                allowedFrames={[]}
                onReadFrame={jest.fn()}
            />
        )

        fireEvent.load(screen.getByTitle('Widget'))

        expect(messageChannel).not.toHaveBeenCalled()
        expect(postMessage).not.toHaveBeenCalled()
    })

    it('reports an unavailable artifact when the trusted runtime does not render in time', () => {
        const onArtifactUnavailable = jest.fn()
        const port = new TestMessagePort()
        render(
            <WidgetArtifactFrame
                artifactUrl="https://example.com/globe.html"
                allowedFrames={[]}
                onReadFrame={jest.fn()}
                onArtifactUnavailable={onArtifactUnavailable}
            />
        )
        const iframe = screen.getByTitle('Widget') as HTMLIFrameElement
        sendNotebookPort(iframe, port)

        act(() => jest.advanceTimersByTime(20_000))
        expect(onArtifactUnavailable).toHaveBeenCalledTimes(1)
    })
})
