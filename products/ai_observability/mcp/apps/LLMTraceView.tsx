import { ChevronLeft } from 'lucide-react'
import { Fragment, type ReactElement, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { callAppTool, type McpApp, trackAppEvent, useHostDisplayMode } from '@posthog/mcp-ui'
import { Badge, Button, Tabs, TabsContent, TabsList, TabsTrigger } from '@posthog/quill'

import type { TraceApi, TraceNodeDetailApi, TraceNodeRawApi } from '../../frontend/generated/api.schemas'
import { AI_APP_EVENTS } from './appEvents'
import { formatTime } from './formatTime'
import { LLMIdChip } from './LLMIdChip'
import { LLMKindPill, LLMSummaryCard } from './LLMSummaryCard'
import { LLMTracePartialValue } from './LLMTracePartialValue'
import { type LLMTraceStepLoad, LLMTraceStepPanel } from './LLMTraceStepPanel'
import { LLMTraceTimeline } from './LLMTraceTimeline'
import { LLMTraceTree } from './LLMTraceTree'
import { partialStatKinds, statParts } from './traceFormat'
import { flattenTree } from './traceTree'

export type LLMTraceData = TraceApi & { _posthogUrl?: string }

/** Rows the full view renders. Bigger traces link to PostHog for the rest. */
const MAX_ROWS = 300

export interface LLMTraceViewProps {
    data: LLMTraceData
    app?: McpApp | null
    openLink?: (url: string) => void
    /** Shows a back button in the header, for a trace opened from another view such as a session. */
    onBack?: () => void
    backLabel?: string
}

export function LLMTraceView({ data, app, openLink, onBack, backLabel = 'Back' }: LLMTraceViewProps): ReactElement {
    const { isFullscreen, supportsFullscreen, requestDisplayMode } = useHostDisplayMode(app)
    // An inline card stays compact only when it can expand. A host without full screen gets everything inline.
    const isCompact = !!app && supportsFullscreen && !isFullscreen
    // Attachment URLs can be signed or data URIs, and openLink records the URL it opens in analytics.
    const openAttachment = (url: string): void => {
        if (app) {
            void app.openLink({ url })
        } else {
            window.open(url, '_blank', 'noopener,noreferrer')
        }
    }
    const rows = useMemo(() => flattenTree(data.tree), [data.tree])
    const [selectedId, setSelectedId] = useState(data.defaultNodeId)
    const [loads, setLoads] = useState<Record<string, LLMTraceStepLoad>>({})
    const [mode, setMode] = useState<'spans' | 'timeline'>('spans')
    const requested = useRef(new Set<string>())
    const rootRef = useRef<HTMLDivElement>(null)
    const headerRef = useRef<HTMLElement>(null)

    // The step list sticks under the header, so it follows the header's height as it wraps.
    useLayoutEffect(() => {
        const root = rootRef.current
        const header = headerRef.current
        if (!root || !header) {
            return
        }
        const observer = new ResizeObserver(() =>
            root.style.setProperty('--trace-header-height', `${header.offsetHeight}px`)
        )
        observer.observe(header)
        return () => observer.disconnect()
    }, [isCompact])

    const loadStep = useCallback(
        (nodeId: string) => {
            if (!app || requested.current.has(nodeId)) {
                return
            }
            requested.current.add(nodeId)
            setLoads((previous) => ({ ...previous, [nodeId]: { status: 'loading' } }))
            callAppTool<TraceNodeDetailApi>(app, 'llma-trace-node-get', {
                id: data.id,
                node_id: nodeId,
                timestamp_hint: data.createdAt,
            }).then(
                (detail) => setLoads((previous) => ({ ...previous, [nodeId]: { status: 'ready', detail } })),
                () => {
                    requested.current.delete(nodeId)
                    setLoads((previous) => ({ ...previous, [nodeId]: { status: 'error' } }))
                }
            )
        },
        [app, data.id, data.createdAt]
    )

    const loadRaw = useMemo(
        () =>
            app
                ? (nodeId: string) =>
                      callAppTool<TraceNodeRawApi>(app, 'llma-trace-node-raw-get', {
                          id: data.id,
                          node_id: nodeId,
                          timestamp_hint: data.createdAt,
                      })
                : undefined,
        [app, data.id, data.createdAt]
    )

    // Prefetches the default step, so the panel is ready when the view opens or expands.
    useEffect(() => loadStep(data.defaultNodeId), [data.defaultNodeId, loadStep])

    useEffect(() => {
        trackAppEvent(AI_APP_EVENTS.traceViewed, {
            display_mode: isFullscreen ? 'fullscreen' : 'inline',
            step_count: rows.length,
            has_error: data.hasError,
            opened_from: onBack ? 'session' : 'tool',
        })
        // One event per trace shown, with the display mode it opened in.
        // oxlint-disable-next-line react-hooks/exhaustive-deps
    }, [data.id])

    const openFullView = (source: string): void => {
        trackAppEvent(AI_APP_EVENTS.fullViewOpened, { app: 'trace', source })
        void requestDisplayMode('fullscreen')
    }

    const selectStep = (nodeId: string, source: 'tree' | 'timeline' = 'tree'): void => {
        setSelectedId(nodeId)
        loadStep(nodeId)
        trackAppEvent(AI_APP_EVENTS.traceStepSelected, {
            kind: rows.find((row) => row.node.id === nodeId)?.node.kind,
            source,
        })
    }

    const selectedNode = rows.find((row) => row.node.id === selectedId)?.node ?? rows[0]?.node
    const partialKinds = partialStatKinds(data)
    const totals = statParts(data.totals)
    const shownRows = rows.slice(0, MAX_ROWS)
    const totalsLine = totals.map((part, index) => (
        <Fragment key={part.kind}>
            {index > 0 ? ' · ' : null}
            <LLMTracePartialValue partial={partialKinds.includes(part.kind)}>{part.text}</LLMTracePartialValue>
        </Fragment>
    ))

    if (isCompact) {
        return (
            <LLMSummaryCard
                kind="Trace"
                title={data.name ?? 'Untitled trace'}
                hasError={data.hasError}
                time={formatTime(data.createdAt)}
                facts={
                    <>
                        {totalsLine}
                        {totals.length > 0 ? ' · ' : null}
                        {rows.length} {rows.length === 1 ? 'step' : 'steps'}
                    </>
                }
                onOpen={() => openFullView('card')}
            />
        )
    }

    return (
        <div ref={rootRef} className="@container flex flex-col">
            {/* Sticky, so the trace's name and totals stay in view while its steps scroll. */}
            <header ref={headerRef} className="sticky top-0 z-10 flex flex-col gap-2 border-b bg-background px-4 py-3">
                {onBack ? (
                    <Button variant="link-muted" size="sm" className="self-start gap-1 px-0" onClick={onBack}>
                        <ChevronLeft className="size-3.5" />
                        {backLabel}
                    </Button>
                ) : null}
                <div className="flex min-w-0 items-center gap-2">
                    <h2 className="m-0 truncate text-base font-semibold">{data.name ?? 'Untitled trace'}</h2>
                    <LLMKindPill kind="Trace" />
                    {data.hasError ? <Badge variant="destructive">Error</Badge> : null}
                </div>
                <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                    <div className="flex max-w-full min-w-0 flex-wrap items-center gap-1.5">
                        <LLMIdChip id={data.id} description="trace ID" />
                        <Badge>{formatTime(data.createdAt)}</Badge>
                        {data.person ? <Badge className="max-w-48 truncate">{data.person.label}</Badge> : null}
                    </div>
                    <span aria-hidden className="grow" />
                    {totals.length > 0 ? (
                        <span className="font-mono text-xs text-muted-foreground">{totalsLine}</span>
                    ) : null}
                </div>
            </header>
            <div className="flex flex-col gap-3 p-4">
                <Tabs
                    value={mode}
                    onValueChange={(value) => {
                        setMode(value as 'spans' | 'timeline')
                        trackAppEvent(AI_APP_EVENTS.traceModeChanged, { mode: value })
                    }}
                >
                    <TabsList variant="line">
                        <TabsTrigger value="spans">Spans</TabsTrigger>
                        <TabsTrigger value="timeline">Timeline</TabsTrigger>
                    </TabsList>
                    <TabsContent value="spans" className="pt-3">
                        <div className="flex flex-col gap-4 @3xl:flex-row">
                            <aside className="flex w-full shrink-0 flex-col gap-2 @3xl:sticky @3xl:top-[calc(var(--trace-header-height)+1rem)] @3xl:max-h-[calc(100vh-var(--trace-header-height)-2rem)] @3xl:w-72 @3xl:self-start @3xl:overflow-y-auto">
                                <LLMTraceTree rows={shownRows} selectedId={selectedId} onSelect={selectStep} />
                                {rows.length > MAX_ROWS && data._posthogUrl && openLink ? (
                                    <Button
                                        variant="link"
                                        size="xs"
                                        className="self-start"
                                        onClick={() => openLink(data._posthogUrl!)}
                                    >
                                        Open in PostHog to see all {rows.length} steps
                                    </Button>
                                ) : null}
                            </aside>
                            <div className="min-w-0 flex-1">
                                {selectedNode ? (
                                    <LLMTraceStepPanel
                                        node={selectedNode}
                                        load={
                                            app
                                                ? (loads[selectedNode.id] ?? { status: 'loading' })
                                                : { status: 'unavailable' }
                                        }
                                        loadRaw={loadRaw}
                                        onRetry={() => loadStep(selectedNode.id)}
                                        openLink={openAttachment}
                                    />
                                ) : (
                                    <p className="m-0 text-sm text-muted-foreground">This trace has no steps.</p>
                                )}
                            </div>
                        </div>
                    </TabsContent>
                    <TabsContent value="timeline" className="pt-3">
                        <LLMTraceTimeline
                            rows={data.timeline.slice(0, MAX_ROWS)}
                            totalMs={data.totalMs}
                            selectedId={selectedId}
                            onSelect={(nodeId) => {
                                selectStep(nodeId, 'timeline')
                                setMode('spans')
                            }}
                        />
                    </TabsContent>
                </Tabs>
            </div>
        </div>
    )
}
