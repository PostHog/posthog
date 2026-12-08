import { ChevronLeft } from 'lucide-react'
import { Fragment, type ReactElement, useEffect, useLayoutEffect, useRef, useState } from 'react'

import { callAppTool, type McpApp, trackAppEvent, useHostDisplayMode } from '@posthog/mcp-ui'
import { Badge, Button, Spinner, Switch } from '@posthog/quill'

import { AI_APP_EVENTS } from './appEvents'
import { formatTime } from './formatTime'
import { LLMIdChip } from './LLMIdChip'
import { LLMSessionTurn } from './LLMSessionTurn'
import { LLMKindPill, LLMSummaryCard } from './LLMSummaryCard'
import { LLMTracePartialValue } from './LLMTracePartialValue'
import { type LLMTraceData, LLMTraceView } from './LLMTraceView'
import { type LLMSessionData, type LLMSessionTurn as LLMSessionTurnData } from './sessionData'
import { formatCostUsd, formatLatencyMs } from './traceFormat'

type OpenedTrace =
    | { status: 'loading'; turn: LLMSessionTurnData }
    | { status: 'ready'; trace: LLMTraceData }
    | { status: 'error'; turn: LLMSessionTurnData }

/** A new day, or a gap the session read marks as a silence, gets its own line. The header already dates the first turn. */
function dividerLabel(turn: LLMSessionTurnData, previous: LLMSessionTurnData | undefined): string | null {
    if (!previous) {
        return null
    }
    const day = (iso: string): string => new Date(iso).toDateString()
    if (day(previous.createdAt) !== day(turn.createdAt)) {
        return new Date(turn.createdAt).toLocaleString(undefined, {
            month: 'short',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
        })
    }
    return turn.silenceBeforeMs !== null ? `${formatLatencyMs(turn.silenceBeforeMs)} later` : null
}

// The app wrapper owns the scrolling box, so the session finds it to keep its place across a trace and back.
function scrollParent(element: HTMLElement | null): HTMLElement | null {
    for (let node = element?.parentElement; node; node = node.parentElement) {
        if (/(auto|scroll)/.test(getComputedStyle(node).overflowY)) {
            return node
        }
    }
    return null
}

export interface LLMSessionViewProps {
    data: LLMSessionData
    app?: McpApp | null
    openLink?: (url: string) => void
}

export function LLMSessionView({ data, app, openLink }: LLMSessionViewProps): ReactElement {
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
    const [turns, setTurns] = useState(data.turns)
    const [nextCursor, setNextCursor] = useState(data.nextCursor)
    const [loadState, setLoadState] = useState<'idle' | 'loading' | 'failed'>('idle')
    const [conversationOnly, setConversationOnly] = useState(false)
    const [opened, setOpened] = useState<OpenedTrace | null>(null)
    const rootRef = useRef<HTMLDivElement>(null)
    const sessionScrollTop = useRef(0)
    const { session } = data
    const turnCount = session?.turnCount ?? turns.length
    const isTraceOpen = opened !== null

    useLayoutEffect(() => {
        const scroller = scrollParent(rootRef.current)
        if (scroller) {
            scroller.scrollTop = isTraceOpen ? 0 : sessionScrollTop.current
        }
    }, [isTraceOpen])

    useEffect(() => {
        trackAppEvent(AI_APP_EVENTS.sessionViewed, {
            display_mode: isFullscreen ? 'fullscreen' : 'inline',
            turn_count: turnCount,
            loaded_turns: data.turns.length,
            errored_turns: session?.erroredTurns ?? null,
        })
        // One event per session shown, with the display mode it opened in.
        // oxlint-disable-next-line react-hooks/exhaustive-deps
    }, [data.id])

    const openFullView = (source: string): void => {
        trackAppEvent(AI_APP_EVENTS.fullViewOpened, { app: 'session', source })
        void requestDisplayMode('fullscreen')
    }

    const backToSessionClick = (): void => {
        trackAppEvent(AI_APP_EVENTS.sessionBackClicked)
        setOpened(null)
    }

    const openTrace = (turn: LLMSessionTurnData): void => {
        if (!app) {
            return
        }
        sessionScrollTop.current = scrollParent(rootRef.current)?.scrollTop ?? 0
        trackAppEvent(AI_APP_EVENTS.sessionTraceOpened, {
            display_mode: isFullscreen ? 'fullscreen' : 'inline',
            has_error: turn.hasError,
        })
        if (isCompact) {
            // The side panel has the room a trace needs, and the click is the gesture the host needs to open it.
            openFullView('trace_from_session')
        }
        setOpened({ status: 'loading', turn })
        callAppTool<LLMTraceData>(app, 'llma-trace-get', { id: turn.id, timestamp_hint: turn.createdAt }).then(
            (trace) =>
                setOpened((current) =>
                    current?.status === 'loading' && current.turn.id === turn.id ? { status: 'ready', trace } : current
                ),
            () =>
                setOpened((current) =>
                    current?.status === 'loading' && current.turn.id === turn.id ? { status: 'error', turn } : current
                )
        )
    }

    const loadMore = (): void => {
        if (!app || !nextCursor) {
            return
        }
        setLoadState('loading')
        callAppTool<LLMSessionData>(app, 'llma-session-get', {
            id: data.id,
            timestamp_hint: session?.firstSeen,
            cursor: nextCursor,
        }).then(
            (page) => {
                setTurns((previous) => [...previous, ...page.turns])
                setNextCursor(page.nextCursor)
                setLoadState('idle')
                trackAppEvent(AI_APP_EVENTS.sessionMoreTurnsLoaded, {
                    loaded_turns: turns.length + page.turns.length,
                    turn_count: turnCount,
                })
            },
            () => setLoadState('failed')
        )
    }

    const facts = session
        ? [
              `${session.turnCount} ${session.turnCount === 1 ? 'turn' : 'turns'}`,
              session.durationMs !== null ? formatLatencyMs(session.durationMs) : null,
              session.totals.costUsd !== null ? formatCostUsd(session.totals.costUsd) : null,
              session.erroredTurns > 0 ? `${session.erroredTurns} with errors` : null,
          ].filter((fact): fact is string => fact !== null)
        : []

    const backToSession = (
        <Button variant="link-muted" size="sm" className="self-start gap-1 px-0" onClick={backToSessionClick}>
            <ChevronLeft className="size-3.5" />
            Back to session
        </Button>
    )

    return (
        <div ref={rootRef}>
            {opened?.status === 'ready' ? (
                <LLMTraceView
                    data={opened.trace}
                    app={app}
                    openLink={openLink}
                    onBack={backToSessionClick}
                    backLabel="Back to session"
                />
            ) : opened ? (
                <div className="flex flex-col">
                    <header className="sticky top-0 z-10 flex flex-col gap-2 border-b bg-background px-4 py-3">
                        {backToSession}
                        <span className="truncate text-base font-semibold ph-no-capture">
                            {opened.turn.name ?? 'Trace'}
                        </span>
                    </header>
                    <p className="m-0 flex items-center gap-2 p-4 text-sm text-muted-foreground">
                        {opened.status === 'loading' ? (
                            <>
                                <Spinner /> Loading the trace…
                            </>
                        ) : (
                            "Couldn't load this trace. Go back and try again, or open the session in PostHog."
                        )}
                    </p>
                </div>
            ) : null}
            {isCompact && !isTraceOpen ? (
                <LLMSummaryCard
                    kind="Session"
                    title={data.title ?? 'Untitled session'}
                    hasError={(session?.erroredTurns ?? 0) > 0}
                    time={session?.firstSeen ? formatTime(session.firstSeen) : null}
                    facts={facts.join(' · ')}
                    onOpen={() => openFullView('card')}
                />
            ) : null}
            {/* Stays mounted under an open trace, so the turns keep what was expanded. */}
            <div className={isTraceOpen || isCompact ? 'hidden' : 'flex flex-col'}>
                {/* Sticky, so the session's title and facts stay in view while its turns scroll. */}
                <header className="sticky top-0 z-10 flex flex-col gap-2 border-b bg-background px-4 py-3">
                    <div className="flex min-w-0 items-start gap-2">
                        <h2 className="m-0 line-clamp-2 min-w-0 text-base font-semibold ph-no-capture">
                            {data.title ?? 'Untitled session'}
                        </h2>
                        <LLMKindPill kind="Session" />
                        <label className="ml-auto flex shrink-0 items-center gap-2 text-sm whitespace-nowrap">
                            <Switch
                                checked={conversationOnly}
                                onCheckedChange={(enabled) => {
                                    setConversationOnly(enabled)
                                    trackAppEvent(AI_APP_EVENTS.sessionConversationOnlyToggled, { enabled })
                                }}
                            />
                            Conversation only
                        </label>
                    </div>
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                        <div className="flex max-w-full min-w-0 flex-wrap items-center gap-1.5">
                            <LLMIdChip id={data.id} description="session ID" />
                            {session ? <Badge>{formatTime(session.firstSeen)}</Badge> : null}
                            {data.person ? <Badge className="max-w-48 truncate">{data.person.label}</Badge> : null}
                        </div>
                        <span aria-hidden className="grow" />
                        {facts.length > 0 ? (
                            <span className="font-mono text-xs text-muted-foreground">
                                <LLMTracePartialValue partial={!!session?.totalsPartial}>
                                    {facts.join(' · ')}
                                </LLMTracePartialValue>
                            </span>
                        ) : null}
                    </div>
                </header>
                <div className="flex flex-col gap-3 p-4">
                    {turns.length === 0 ? (
                        <p className="m-0 text-sm text-muted-foreground">
                            No turns to show. Open the session in PostHog to check its traces.
                        </p>
                    ) : (
                        <ol className="m-0 flex list-none flex-col gap-4 p-0">
                            {turns.map((turn, index) => {
                                const divider = dividerLabel(turn, turns[index - 1])
                                return (
                                    <Fragment key={turn.id}>
                                        {divider ? (
                                            <li
                                                role="separator"
                                                className="flex items-center gap-3 text-xs font-semibold text-muted-foreground"
                                            >
                                                <span className="flex-1 border-t" />
                                                {divider}
                                                <span className="flex-1 border-t" />
                                            </li>
                                        ) : null}
                                        <LLMSessionTurn
                                            turn={turn}
                                            conversationOnly={conversationOnly}
                                            onOpenTrace={app ? () => openTrace(turn) : undefined}
                                            openLink={openAttachment}
                                        />
                                    </Fragment>
                                )
                            })}
                        </ol>
                    )}
                    {nextCursor && app ? (
                        <Button
                            variant="outline"
                            size="sm"
                            className="self-start"
                            disabled={loadState === 'loading'}
                            onClick={loadMore}
                        >
                            {loadState === 'loading'
                                ? 'Loading turns…'
                                : loadState === 'failed'
                                  ? "Couldn't load more turns. Try again"
                                  : 'Load more turns'}
                        </Button>
                    ) : null}
                </div>
            </div>
        </div>
    )
}
