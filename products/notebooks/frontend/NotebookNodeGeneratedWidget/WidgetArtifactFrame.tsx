import { useValues } from 'kea'
import { useEffect, useRef } from 'react'

import { themeLogic } from 'lib/logic/themeLogic'
import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'

import type { WidgetFrameApi } from 'products/notebooks/frontend/generated/api.schemas'

import { createWidgetHostMessageRouter, readWidgetFrame, updateCanvasSession } from './widgetArtifactBridge'
import type { NotebookCanvasSession } from './widgetFrameSession'

export type WidgetArtifactFrameProps = {
    artifactUrl: string
    title?: string
    canvas?: NotebookCanvasSession
    inputs?: NotebookVariable[]
    onConfirmInput?: (name: string, value: unknown, signal: AbortSignal) => Promise<void>
    onSetInput?: (name: string, value: unknown, signal: AbortSignal) => void | Promise<void>
    pendingFrames?: string[]
    frameUpdates?: Record<string, number>
    onStreamingChange?: (active: boolean) => void
    allowedFrames: string[]
    onReadFrame: (
        name: string,
        offset: number,
        limit: number,
        runId: string | undefined,
        signal: AbortSignal
    ) => Promise<WidgetFrameApi>
    onArtifactUnavailable?: () => void
    onError?: (message?: string) => void
    onRendered?: () => void
}

export function WidgetArtifactFrame({
    artifactUrl,
    title,
    allowedFrames,
    canvas,
    inputs: notebookInputs,
    onConfirmInput,
    onSetInput,
    frameUpdates: notebookFrames,
    pendingFrames: notebookPending,
    onStreamingChange,
    onReadFrame,
    onArtifactUnavailable,
    onError,
    onRendered,
}: WidgetArtifactFrameProps): JSX.Element {
    const inputs = canvas?.inputs ?? notebookInputs
    const frameUpdates = canvas?.frames ?? notebookFrames
    const pendingFrames = canvas ? canvas.pendingFrames : notebookPending
    const { isDarkModeOn } = useValues(themeLogic)
    const theme = isDarkModeOn ? 'dark' : 'light'
    const iframeRef = useRef<HTMLIFrameElement>(null)
    const artifactPortRef = useRef<MessagePort | null>(null)
    const connectionDisposeRef = useRef<(() => void) | null>(null)
    const renderTimeoutRef = useRef<number | null>(null)
    const hasLoadedRef = useRef(false)
    const initialTheme = useRef(theme).current
    const updatePort = useRef<() => void>(() => {})
    const latest = useRef({
        canvas,
        inputs,
        onConfirmInput,
        onSetInput,
        frameUpdates,
        pendingFrames,
        onStreamingChange,
        allowedFrames,
        onArtifactUnavailable,
        onError,
        onReadFrame,
        onRendered,
        theme,
    })
    latest.current = {
        canvas,
        inputs,
        onConfirmInput,
        onSetInput,
        frameUpdates,
        pendingFrames,
        onStreamingChange,
        allowedFrames,
        onArtifactUnavailable,
        onError,
        onReadFrame,
        onRendered,
        theme,
    }

    const themedArtifactUrl = new URL(artifactUrl)
    // Artifact HTML is cached immutably, so a new URL must pick up the pointer-lock CSP.
    themedArtifactUrl.searchParams.set('sandbox', 'allow-pointer-lock')
    themedArtifactUrl.hash = `theme=${initialTheme}`
    const themedArtifactHref = themedArtifactUrl.href

    const clearConnection = (): void => {
        connectionDisposeRef.current?.()
        connectionDisposeRef.current = null
        artifactPortRef.current = null
        if (renderTimeoutRef.current !== null) {
            window.clearTimeout(renderTimeoutRef.current)
            renderTimeoutRef.current = null
        }
    }

    const connect = (port: MessagePort): void => {
        if (renderTimeoutRef.current !== null) {
            window.clearTimeout(renderTimeoutRef.current)
        }
        artifactPortRef.current = port
        const runIds = new Map<string, { revision: number | string; runId: string }>()
        const initialFrames = new Map<string, Promise<WidgetFrameApi>>()
        const pageRequests = new Map<string, Promise<WidgetFrameApi>>()
        const waitingForFrames = new Set<() => void>()
        const waitForFrame = (name: string, signal: AbortSignal): Promise<void> => {
            if (
                !latest.current.pendingFrames?.includes(name) ||
                latest.current.canvas?.availableFrames?.includes(name)
            ) {
                return Promise.resolve()
            }
            return new Promise((resolve, reject) => {
                const settle = (): void => {
                    if (
                        signal.aborted ||
                        !latest.current.pendingFrames?.includes(name) ||
                        latest.current.canvas?.availableFrames?.includes(name)
                    ) {
                        waitingForFrames.delete(settle)
                        signal.removeEventListener('abort', settle)
                        if (signal.aborted) {
                            reject(new DOMException('Aborted', 'AbortError'))
                        } else {
                            resolve()
                        }
                    }
                }
                waitingForFrames.add(settle)
                signal.addEventListener('abort', settle, { once: true })
                settle()
            })
        }
        const waitForFrameReady = (name: string, _offset: number, _limit: number, signal: AbortSignal): Promise<void> =>
            waitForFrame(name, signal)
        let lastUpdates = latest.current.frameUpdates
        let sentPending = '[]'
        let sentAvailable: string | undefined
        let sentInputs: string | undefined
        let sentRefresh: string | undefined
        let streaming: WidgetArtifactFrameProps['onStreamingChange']
        updatePort.current = () => {
            waitingForFrames.forEach((settle) => settle())
            const { inputs, frameUpdates } = latest.current
            const frames = latest.current.allowedFrames.filter((name) => frameUpdates?.[name] !== lastUpdates?.[name])
            lastUpdates = frameUpdates
            const serialized = JSON.stringify(inputs ?? [])
            const sendInputs = serialized !== sentInputs
            const pending = latest.current.pendingFrames ?? []
            const nextPending = JSON.stringify(pending)
            const sendPending = nextPending !== sentPending
            const available = latest.current.canvas?.availableFrames ?? []
            const nextAvailable = JSON.stringify(available)
            const sendAvailable = nextAvailable !== sentAvailable
            const refreshState = latest.current.canvas?.refreshState
            const nextRefresh = JSON.stringify(refreshState)
            const sendRefresh = nextRefresh !== sentRefresh
            if (frames.length || sendInputs || sendPending || sendAvailable || sendRefresh) {
                sentRefresh = nextRefresh
                sentPending = nextPending
                sentAvailable = nextAvailable
                sentInputs = serialized
                port.postMessage({
                    channel: 'posthog-canvas',
                    type: 'notebook-update',
                    frames,
                    ...(sendRefresh ? { refreshState } : {}),
                    ...(sendPending ? { pending } : {}),
                    ...(sendAvailable ? { available } : {}),
                    ...(sendInputs ? { inputs: inputs ?? [] } : {}),
                })
            }
        }
        const router = createWidgetHostMessageRouter(
            (message) => port.postMessage(message),
            () => ({
                onConfirmInput: latest.current.canvas ? undefined : latest.current.onConfirmInput,
                live: !!latest.current.canvas || !!streaming || !!latest.current.inputs?.length,
                onSetInput: latest.current.canvas ? undefined : latest.current.onSetInput,
                onCanvasCommand: latest.current.canvas
                    ? (payload) => updateCanvasSession(latest.current.canvas!, payload)
                    : undefined,
                onFrameWatch: (name) => {
                    if (
                        !latest.current.canvas &&
                        !streaming &&
                        latest.current.allowedFrames.includes(name) &&
                        latest.current.onStreamingChange
                    ) {
                        streaming = latest.current.onStreamingChange
                        streaming(true)
                    }
                },
                onDataReady: latest.current.canvas
                    ? (payload, signal) =>
                          readWidgetFrame(latest.current.allowedFrames, waitForFrameReady, payload, signal)
                    : undefined,
                onDataRequest: async (_method, payload, signal) =>
                    await readWidgetFrame(
                        latest.current.allowedFrames,
                        async (name, offset, limit, requestSignal) => {
                            if (latest.current.canvas) {
                                return latest.current.onReadFrame(name, offset, limit, undefined, requestSignal)
                            }
                            const revision = latest.current.frameUpdates?.[name] ?? 0
                            const cacheKey = JSON.stringify([name, revision])
                            const pinned = runIds.get(name)
                            let runId = pinned?.revision === revision ? pinned.runId : undefined
                            const pinRun = (id: string): void => {
                                if ((latest.current.frameUpdates?.[name] ?? 0) === revision) {
                                    runIds.set(name, { revision, runId: id })
                                }
                            }
                            const pageKey = (): string => `${cacheKey}:${runId ?? 'initial'}:${offset}:${limit}`
                            const cachedPage = pageRequests.get(pageKey())
                            if (cachedPage) {
                                return await cachedPage
                            }
                            const loadPage = async (): Promise<WidgetFrameApi> => {
                                if (!runId) {
                                    const pendingInitialFrame = initialFrames.get(cacheKey)
                                    if (pendingInitialFrame) {
                                        runId = (await pendingInitialFrame).runId
                                    } else {
                                        const firstFrame = latest.current.onReadFrame(
                                            name,
                                            offset,
                                            limit,
                                            undefined,
                                            requestSignal
                                        )
                                        initialFrames.set(cacheKey, firstFrame)
                                        try {
                                            const frame = await firstFrame
                                            pinRun(frame.runId)
                                            return frame
                                        } finally {
                                            initialFrames.delete(cacheKey)
                                        }
                                    }
                                }
                                const frame = await latest.current.onReadFrame(
                                    name,
                                    offset,
                                    limit,
                                    runId,
                                    requestSignal
                                )
                                pinRun(frame.runId)
                                return frame
                            }
                            const request = loadPage()
                            const initialPageKey = pageKey()
                            pageRequests.set(initialPageKey, request)
                            try {
                                return await request
                            } finally {
                                pageRequests.delete(initialPageKey)
                            }
                        },
                        payload,
                        signal
                    ),
                onError: (message) => latest.current.onError?.(message),
                onRendered: () => {
                    if (renderTimeoutRef.current !== null) {
                        window.clearTimeout(renderTimeoutRef.current)
                        renderTimeoutRef.current = null
                    }
                    latest.current.onRendered?.()
                },
            }),
            () => {
                if (artifactPortRef.current === port) {
                    clearConnection()
                    latest.current.onArtifactUnavailable?.()
                }
            }
        )
        const receiveArtifactMessage = (event: MessageEvent): Promise<void> => router.route(event.data)
        port.addEventListener('message', receiveArtifactMessage)
        connectionDisposeRef.current = () => {
            streaming?.(false)
            updatePort.current = () => {}
            port.removeEventListener('message', receiveArtifactMessage)
            router.dispose()
            port.close()
        }
        port.start()
        updatePort.current()
        port.postMessage({ channel: 'posthog-canvas', type: 'set-theme', theme: latest.current.theme })
        renderTimeoutRef.current = window.setTimeout(() => latest.current.onArtifactUnavailable?.(), 20_000)
    }

    useEffect(() => {
        clearConnection()
        hasLoadedRef.current = false
        const iframe = iframeRef.current
        if (!iframe?.contentWindow) {
            latest.current.onArtifactUnavailable?.()
            return
        }
        const expectedWindow = iframe.contentWindow
        const receiveNotebookPort = (event: MessageEvent): void => {
            if (
                artifactPortRef.current ||
                event.source !== expectedWindow ||
                event.data?.channel !== 'posthog-canvas' ||
                event.data?.type !== 'notebook-connect' ||
                !event.ports[0]
            ) {
                return
            }
            // The trusted runtime is injected before generated application code. Accepting only its first port
            // prevents a document loaded by a later self-navigation from acquiring the notebook data bridge.
            window.removeEventListener('message', receiveNotebookPort)
            connect(event.ports[0])
            latest.current.canvas?.setLegacyControls(event.data.notebookRefresh !== 1)
        }
        window.addEventListener('message', receiveNotebookPort)
        iframe.src = themedArtifactHref
        renderTimeoutRef.current = window.setTimeout(() => latest.current.onArtifactUnavailable?.(), 20_000)
        return () => {
            window.removeEventListener('message', receiveNotebookPort)
            clearConnection()
        }
    }, [themedArtifactHref])

    useEffect(() => {
        artifactPortRef.current?.postMessage({ channel: 'posthog-canvas', type: 'set-theme', theme })
    }, [theme])

    useEffect(() => updatePort.current(), [inputs, frameUpdates, pendingFrames, canvas])

    return (
        <iframe
            ref={iframeRef}
            title={title || 'Widget'}
            sandbox="allow-scripts allow-pointer-lock"
            referrerPolicy="no-referrer"
            className={`w-full h-full border-0 bg-primary ${
                theme === 'dark' ? '[color-scheme:dark]' : '[color-scheme:light]'
            }`}
            onLoad={() => {
                if (hasLoadedRef.current) {
                    clearConnection()
                    latest.current.onArtifactUnavailable?.()
                    return
                }
                hasLoadedRef.current = true
            }}
            onError={() => onArtifactUnavailable?.()}
        />
    )
}
