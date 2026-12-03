import { coerceNotebookVariableValue, type NotebookVariableValue } from 'scenes/notebooks/Notebook/notebookVariables'

import { acceptsNotebookInputValue, allowedByInput } from '../notebookInputValue'
import type { NotebookCanvasSession } from './widgetFrameSession'

const CANVAS_CHANNEL = 'posthog-canvas'
export const NOTEBOOK_FRAME_KEY_PREFIX = '__posthog_notebook_frame__:'
const CANVAS_INPUT_KEY_PREFIX = '__posthog_notebook_input__:'
const MAX_CONCURRENT_REQUESTS = 8
const MAX_TOTAL_REQUESTS = 200
const MAX_TOTAL_MESSAGES = MAX_TOTAL_REQUESTS + 16
const MAX_TOTAL_RESPONSE_BYTES = 32 * 1024 * 1024
const MAX_REQUEST_KEY_LENGTH = 8 * 1024
const MAX_MESSAGE_ID_LENGTH = 128
const MAX_FRAME_PAGE_ROWS = 500
const REQUEST_TIMEOUT_MS = 30_000

type ArtifactMessage = {
    channel?: unknown
    type?: unknown
    id?: unknown
    method?: unknown
    payload?: unknown
    message?: unknown
}

export async function readWidgetFrame<T>(
    allowedFrames: string[],
    loadFrame: (name: string, offset: number, limit: number, signal: AbortSignal) => Promise<T>,
    payload: unknown,
    signal: AbortSignal
): Promise<T> {
    const key =
        typeof payload === 'object' && payload !== null && typeof (payload as { key?: unknown }).key === 'string'
            ? (payload as { key: string }).key
            : ''
    const encodedRequest = key.startsWith(NOTEBOOK_FRAME_KEY_PREFIX) ? key.slice(NOTEBOOK_FRAME_KEY_PREFIX.length) : ''
    const [encodedName = '', rawOffset = '0', rawLimit = '100'] = encodedRequest.split(':')
    const name = decodeURIComponent(encodedName)
    const offset = Number(rawOffset)
    const limit = Number(rawLimit)
    if (!name || !allowedFrames.includes(name)) {
        throw new Error('This dataframe is not available to the widget')
    }
    if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(limit) || limit < 1) {
        throw new Error('The dataframe page is invalid')
    }
    return await loadFrame(name, offset, Math.min(limit, MAX_FRAME_PAGE_ROWS), signal)
}

export type WidgetHostCallbacks = {
    onDataReady?: (payload: unknown, signal: AbortSignal) => Promise<void>
    onDataRequest: (method: string, payload: unknown, signal: AbortSignal) => Promise<unknown> | unknown
    live?: boolean
    onCanvasCommand?: (payload: unknown) => { value: NotebookVariableValue } | void
    onFrameWatch?: (name: string) => void
    onConfirmInput?: (key: string, value: unknown, signal: AbortSignal) => Promise<void>
    onSetInput?: (key: string, value: unknown, signal: AbortSignal) => void | Promise<void>
    onError?: (message?: string) => void
    onRendered?: () => void
}

export function updateCanvasSession(
    session: NotebookCanvasSession,
    payload: unknown
): { value: NotebookVariableValue } | void {
    if (
        !payload ||
        typeof payload !== 'object' ||
        !('key' in payload) ||
        typeof payload.key !== 'string' ||
        !('value' in payload)
    ) {
        throw new Error('Invalid canvas input')
    }
    if (payload.key === '__posthog_notebook_refresh__:apply' && payload.value === true) {
        session.apply()
        return
    }
    if (payload.key === '__posthog_notebook_refresh__:auto' && typeof payload.value === 'boolean') {
        session.setAuto(payload.value)
        return
    }
    if (!payload.key.startsWith(CANVAS_INPUT_KEY_PREFIX)) {
        throw new Error('Invalid canvas input')
    }
    const name = payload.key.slice(CANVAS_INPUT_KEY_PREFIX.length)
    const input = session.inputs.find((item) => item.name === name)
    if (!input) {
        throw new Error('This input is unavailable for this canvas')
    }
    const value = payload.value
    const inputKind = input.kind === 'query_select' && value !== null ? 'select' : input.kind
    if (!acceptsNotebookInputValue(input.type, value) || !allowedByInput({ ...input, input_kind: inputKind }, value)) {
        throw new Error('The value is invalid for this canvas input')
    }
    session.changeInput(input.name, value)
    return { value: coerceNotebookVariableValue(input.type, value) }
}

export type WidgetHostMessageRouter = {
    route: (message: unknown) => Promise<void>
    dispose: () => void
}

export function createWidgetHostMessageRouter(
    post: (message: Record<string, unknown>) => void,
    callbacks: () => WidgetHostCallbacks,
    onExhausted?: () => void
): WidgetHostMessageRouter {
    let activeRequests = 0
    let totalRequests = 0
    let totalMessages = 0
    let totalResponseBytes = 0
    let readWindowStart = performance.now()
    let messageWindowStart = readWindowStart
    let disposed = false
    const activeControllers = new Set<AbortController>()
    const activeCancellations = new Set<() => void>()
    const activeTimeouts = new Set<ReturnType<typeof setTimeout>>()

    const dispose = (): void => {
        if (disposed) {
            return
        }
        disposed = true
        for (const controller of activeControllers) {
            controller.abort()
        }
        activeControllers.clear()
        for (const cancel of activeCancellations) {
            cancel()
        }
        activeCancellations.clear()
        for (const timeoutId of activeTimeouts) {
            clearTimeout(timeoutId)
        }
        activeTimeouts.clear()
    }

    const exhaust = (): void => {
        if (disposed) {
            return
        }
        dispose()
        onExhausted?.()
    }

    const route = async (raw: unknown): Promise<void> => {
        if (disposed) {
            return
        }
        const { live, onSetInput, onCanvasCommand } = callbacks()
        if (live) {
            const now = performance.now()
            if (now - messageWindowStart >= 1_000) {
                totalMessages = 0
                messageWindowStart = now
            }
            if (now - readWindowStart >= 60_000) {
                totalRequests = 0
                totalResponseBytes = 0
                readWindowStart = now
            }
        }
        totalMessages += 1
        if (totalMessages > MAX_TOTAL_MESSAGES) {
            exhaust()
            return
        }
        if (typeof raw !== 'object' || raw === null) {
            return
        }
        const message = raw as ArtifactMessage
        if (message.channel !== CANVAS_CHANNEL) {
            return
        }
        if (message.type === 'notebook-watch' && 'name' in message && typeof message.name === 'string') {
            callbacks().onFrameWatch?.(message.name)
            return
        }
        if (message.type === 'error') {
            callbacks().onError?.(typeof message.message === 'string' ? message.message.slice(0, 500) : undefined)
            return
        }
        if (message.type === 'rendered') {
            callbacks().onRendered?.()
            return
        }
        if (
            message.type === 'data-request' &&
            !(live && message.method === 'stateSet' && (onSetInput || onCanvasCommand))
        ) {
            totalRequests += 1
            if (totalRequests > MAX_TOTAL_REQUESTS && !live) {
                exhaust()
                return
            }
        }
        if (
            message.type !== 'data-request' ||
            typeof message.id !== 'string' ||
            message.id.length > MAX_MESSAGE_ID_LENGTH ||
            typeof message.method !== 'string'
        ) {
            return
        }
        if (message.method !== 'stateGet' && !(message.method === 'stateSet' && (onSetInput || onCanvasCommand))) {
            post({
                channel: CANVAS_CHANNEL,
                type: 'data-response',
                id: message.id,
                ok: false,
                error: 'This Canvas method is not available in notebook widgets',
            })
            return
        }

        const requestKey =
            typeof message.payload === 'object' &&
            message.payload !== null &&
            typeof (message.payload as { key?: unknown }).key === 'string'
                ? (message.payload as { key: string }).key
                : null
        if (
            (message.method === 'stateGet' &&
                (totalRequests > MAX_TOTAL_REQUESTS || totalResponseBytes >= MAX_TOTAL_RESPONSE_BYTES)) ||
            activeRequests >= MAX_CONCURRENT_REQUESTS ||
            requestKey === null ||
            requestKey.length > MAX_REQUEST_KEY_LENGTH
        ) {
            post({
                channel: CANVAS_CHANNEL,
                type: 'data-response',
                id: message.id,
                ok: false,
                error: 'Widget data request exceeds runtime limits',
            })
            return
        }

        activeRequests += 1
        const controller = new AbortController()
        activeControllers.add(controller)
        let cancelRequest = (): void => undefined
        const cancellation = new Promise<never>((_, reject) => {
            cancelRequest = () => reject(new Error('Widget data request canceled'))
        })
        activeCancellations.add(cancelRequest)
        let timeoutId: ReturnType<typeof setTimeout> | undefined
        const name = requestKey.slice(CANVAS_INPUT_KEY_PREFIX.length)
        const value = (message.payload as { value?: unknown }).value
        try {
            const ready = callbacks().onDataReady
            if (message.method === 'stateGet' && ready) {
                await Promise.race([
                    ready(message.payload, controller.signal),
                    cancellation,
                    new Promise<never>((_, reject) => {
                        timeoutId = setTimeout(
                            () => {
                                controller.abort()
                                reject(new Error('Widget source did not finish updating'))
                            },
                            5 * 60 * 1000
                        )
                        activeTimeouts.add(timeoutId)
                    }),
                ])
                clearTimeout(timeoutId)
                activeTimeouts.delete(timeoutId!)
                timeoutId = undefined
            }
            if (message.method === 'stateSet' && !onCanvasCommand) {
                if (!requestKey.startsWith(CANVAS_INPUT_KEY_PREFIX)) {
                    throw new Error('This notebook input is unavailable.')
                }
                const confirm = callbacks().onConfirmInput
                if (confirm) {
                    await Promise.race([confirm(name, value, controller.signal), cancellation])
                }
            }
            if (disposed || controller.signal.aborted) {
                return
            }
            const request = Promise.resolve().then(async () => {
                if (message.method === 'stateSet') {
                    const current = callbacks()
                    if (onCanvasCommand) {
                        if (!current.onCanvasCommand) {
                            throw new Error('This canvas input is unavailable.')
                        }
                        return current.onCanvasCommand(message.payload) ?? null
                    }
                    const set = current.onSetInput
                    if (!set) {
                        throw new Error('This notebook input is unavailable.')
                    }
                    await set(name, value, controller.signal)
                    return null
                }
                return callbacks().onDataRequest('stateGet', message.payload, controller.signal)
            })
            const result = await Promise.race([
                request,
                cancellation,
                new Promise<never>((_, reject) => {
                    const timer = setTimeout(() => {
                        activeTimeouts.delete(timer)
                        controller.abort()
                        reject(new Error('Widget data request timed out'))
                    }, REQUEST_TIMEOUT_MS)
                    timeoutId = timer
                    activeTimeouts.add(timer)
                }),
            ])
            if (disposed) {
                return
            }
            if (message.method === 'stateGet') {
                const responseBytes = new TextEncoder().encode(JSON.stringify(result)).byteLength
                if (totalResponseBytes + responseBytes > MAX_TOTAL_RESPONSE_BYTES) {
                    if (live) {
                        totalResponseBytes = MAX_TOTAL_RESPONSE_BYTES
                        throw new Error('Widget dataframe refresh limit reached. Try again in a minute.')
                    }
                    exhaust()
                    return
                }
                totalResponseBytes += responseBytes
            }
            post({ channel: CANVAS_CHANNEL, type: 'data-response', id: message.id, ok: true, result })
        } catch (error) {
            if (disposed) {
                return
            }
            post({
                channel: CANVAS_CHANNEL,
                type: 'data-response',
                id: message.id,
                ok: false,
                error: error instanceof Error ? error.message : 'Widget data request failed',
            })
        } finally {
            if (timeoutId !== undefined) {
                clearTimeout(timeoutId)
                activeTimeouts.delete(timeoutId)
            }
            activeControllers.delete(controller)
            activeCancellations.delete(cancelRequest)
            activeRequests -= 1
        }
    }

    return { route, dispose }
}
