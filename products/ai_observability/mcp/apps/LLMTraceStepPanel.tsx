import { type ReactElement, useEffect, useState } from 'react'

import { DescriptionList, type DescriptionListItem, trackAppEvent } from '@posthog/mcp-ui'
import { Badge, Button, Spinner, Tabs, TabsContent, TabsList, TabsTrigger } from '@posthog/quill'

import type {
    TraceJsonSideApi,
    TraceMessagesSideApi,
    TraceNodeApi,
    TraceNodeDetailApi,
    TraceNodeRawApi,
} from '../../frontend/generated/api.schemas'
import { AI_APP_EVENTS } from './appEvents'
import { formatTime } from './formatTime'
import { LLMTraceJsonTree } from './LLMTraceJsonTree'
import { LLMTraceKindGlyph } from './LLMTraceKindGlyph'
import { LLMTraceMessages } from './LLMTraceMessages'
import { formatCostUsd, formatLatencyMs, formatTokenCounts, statParts } from './traceFormat'

export type LLMTraceStepLoad =
    | { status: 'loading' }
    | { status: 'ready'; detail: TraceNodeDetailApi }
    | { status: 'error' }
    /** The host cannot call tools from the app, so step content cannot load here. */
    | { status: 'unavailable' }

function isEmptySide(side: TraceMessagesSideApi | TraceJsonSideApi): boolean {
    return side.kind === 'messages'
        ? side.messages.length === 0
        : side.value === null || side.value === undefined || side.value === ''
}

function Side({
    title,
    side,
    emptyText,
    startAtLastUser = false,
    openLink,
}: {
    title: string
    side: TraceMessagesSideApi | TraceJsonSideApi
    emptyText: string
    startAtLastUser?: boolean
    openLink?: (url: string) => void
}): ReactElement {
    return (
        <section className="flex flex-col gap-2">
            <h4 className="m-0 text-sm font-semibold">{title}</h4>
            {isEmptySide(side) ? (
                <p className="m-0 text-sm text-muted-foreground">{emptyText}</p>
            ) : side.kind === 'messages' ? (
                <LLMTraceMessages messages={side.messages} startAtLastUser={startAtLastUser} openLink={openLink} />
            ) : typeof side.value === 'string' ? (
                <p className="m-0 whitespace-pre-wrap break-words text-sm ph-no-capture">{side.value}</p>
            ) : (
                <LLMTraceJsonTree value={side.value} />
            )}
        </section>
    )
}

/** The step's facts, as the web step panel's Details tab lists them. Facts from the step read wait for it. */
function detailItems(node: TraceNodeApi, detail: TraceNodeDetailApi | null): DescriptionListItem[] {
    const { stats } = node
    const metadata = detail?.metadata
    const cache = [
        stats.cacheReadTokens ? `${stats.cacheReadTokens.toLocaleString('en-US')} read` : null,
        stats.cacheWriteTokens ? `${stats.cacheWriteTokens.toLocaleString('en-US')} write` : null,
    ].filter(Boolean)
    const rows: [string, string | number | null | undefined][] = [
        ['Model', node.model],
        ['Provider', metadata?.provider],
        ['Temperature', metadata?.temperature],
        ['Tokens', formatTokenCounts(stats.inputTokens, stats.outputTokens)],
        ['Cache', cache.length > 0 ? cache.join(' · ') : null],
        ['Latency', stats.latencyMs !== null ? formatLatencyMs(stats.latencyMs) : null],
        ['Cost', stats.costUsd !== null ? formatCostUsd(stats.costUsd) : null],
        ['Prompt', metadata?.promptName ? `${metadata.promptName} v${metadata.promptVersion ?? '?'}` : null],
        ['Session', metadata?.sessionId],
        ['Time', detail?.event ? formatTime(detail.event.timestamp) : null],
    ]
    return rows.flatMap(([label, value]) =>
        value !== null && value !== undefined ? [{ label, value: <span className="font-mono">{value}</span> }] : []
    )
}

function RawEvent({
    nodeId,
    loadRaw,
}: {
    nodeId: string
    loadRaw: (nodeId: string) => Promise<TraceNodeRawApi>
}): ReactElement {
    const [raw, setRaw] = useState<TraceNodeRawApi | 'loading' | 'error'>('loading')

    useEffect(() => {
        let isCurrent = true
        setRaw('loading')
        loadRaw(nodeId).then(
            (result) => isCurrent && setRaw(result),
            () => isCurrent && setRaw('error')
        )
        return () => {
            isCurrent = false
        }
    }, [nodeId, loadRaw])

    if (raw === 'loading') {
        return (
            <p className="m-0 flex items-center gap-2 text-sm text-muted-foreground">
                <Spinner /> Loading the raw event…
            </p>
        )
    }
    if (raw === 'error') {
        return (
            <p className="m-0 text-sm text-muted-foreground">
                Couldn't load the raw event. Open the trace in PostHog to see it.
            </p>
        )
    }
    if (!raw.event) {
        return <p className="m-0 text-sm text-muted-foreground">No event was captured for this step.</p>
    }
    return <LLMTraceJsonTree value={raw.event} />
}

export interface LLMTraceStepPanelProps {
    node: TraceNodeApi
    load: LLMTraceStepLoad
    /** Reads the step's event as ingested, for the Raw tab. Missing when the host cannot call tools. */
    loadRaw?: (nodeId: string) => Promise<TraceNodeRawApi>
    /** Reads the step again after its read failed. */
    onRetry?: () => void
    openLink?: (url: string) => void
}

export function LLMTraceStepPanel({ node, load, loadRaw, onRetry, openLink }: LLMTraceStepPanelProps): ReactElement {
    return (
        <div className="flex min-w-0 flex-col gap-3">
            <header className="flex flex-col gap-1.5">
                <div className="flex min-w-0 items-center gap-2">
                    <LLMTraceKindGlyph kind={node.kind} size="medium" />
                    <h3 className="m-0 truncate text-base font-semibold">{node.name}</h3>
                </div>
                <div className="flex flex-wrap items-center gap-1">
                    {statParts(node.stats).map((part) => (
                        <Badge key={part.kind} className="font-mono">
                            {part.text}
                        </Badge>
                    ))}
                    {node.model ? <Badge className="font-mono">{node.model}</Badge> : null}
                    {node.hasError ? <Badge variant="destructive">Error</Badge> : null}
                </div>
            </header>
            <Tabs
                defaultValue="messages"
                onValueChange={(tab) => trackAppEvent(AI_APP_EVENTS.traceStepTabChanged, { tab, kind: node.kind })}
            >
                <TabsList variant="line">
                    <TabsTrigger value="messages">Messages</TabsTrigger>
                    <TabsTrigger value="details">Details</TabsTrigger>
                    <TabsTrigger value="raw">Raw</TabsTrigger>
                </TabsList>
                <TabsContent value="messages" className="pt-3">
                    {load.status === 'loading' ? (
                        <p className="m-0 flex items-center gap-2 text-sm text-muted-foreground">
                            <Spinner /> Loading this step…
                        </p>
                    ) : load.status === 'error' ? (
                        <div className="flex flex-col items-start gap-2">
                            <p className="m-0 text-sm text-muted-foreground">
                                Couldn't load this step. Open the trace in PostHog to see its input and output.
                            </p>
                            {onRetry ? (
                                <Button variant="outline" size="xs" onClick={onRetry}>
                                    Try again
                                </Button>
                            ) : null}
                        </div>
                    ) : load.status === 'unavailable' ? (
                        <p className="m-0 text-sm text-muted-foreground">
                            This app can't load step content here. Open the trace in PostHog to see its input and
                            output.
                        </p>
                    ) : (
                        <div className="flex flex-col gap-3" data-attr="llm-trace-step-content">
                            {load.detail.error ? (
                                <pre className="m-0 whitespace-pre-wrap break-words rounded-md border border-destructive p-2 font-mono text-xs text-destructive-foreground ph-no-capture">
                                    {load.detail.error}
                                </pre>
                            ) : null}
                            <Side
                                title="Input"
                                side={load.detail.content.input}
                                emptyText="No input captured."
                                startAtLastUser
                                openLink={openLink}
                            />
                            <Side
                                title="Output"
                                side={load.detail.content.output}
                                emptyText="No output captured."
                                openLink={openLink}
                            />
                        </div>
                    )}
                </TabsContent>
                <TabsContent value="details" className="pt-3">
                    <DescriptionList items={detailItems(node, load.status === 'ready' ? load.detail : null)} />
                </TabsContent>
                <TabsContent value="raw" className="pt-3">
                    {loadRaw ? (
                        <RawEvent nodeId={node.id} loadRaw={loadRaw} />
                    ) : (
                        <p className="m-0 text-sm text-muted-foreground">
                            This app can't load the raw event here. Open the trace in PostHog to see it.
                        </p>
                    )}
                </TabsContent>
            </Tabs>
        </div>
    )
}
