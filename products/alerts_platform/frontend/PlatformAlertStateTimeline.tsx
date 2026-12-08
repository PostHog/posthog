import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'
import { useResizeObserver } from 'lib/hooks/useResizeObserver'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { cn } from 'lib/utils/css-classes'
import { shortTimeZone } from 'lib/utils/timezones'

import {
    PlatformAlertStateEnumApi as PlatformAlertStateApi,
    PlatformAlertStateIntervalApi,
} from './generated/api.schemas'
import { STATUS_LABELS } from './platformAlertFormat'

// Snap the hairline to the nearest state-transition boundary when the cursor is within
// this many pixels — users care about "when did it change" far more than arbitrary mid-
// interval timestamps.
const SNAP_THRESHOLD_PX = 6

// Minimum rendered width for an interval. At 5 min/px a 1-min fire is 0.2px and disappears;
// enforcing 2px ensures every transition is visible. Short intervals steal a bit of width
// from long neighbors — a worthwhile trade since "did it fire at all" matters more than
// exact proportional fidelity for long quiet periods.
const MIN_INTERVAL_PX = 2

// The segments sit inside a bordered row, so they get the measured width minus both borders.
const BAR_BORDER_PX = 1

const PX_PER_AXIS_LABEL = 64
const AXIS_HOUR_STEPS = [1, 2, 3, 4, 6, 8, 12] as const

// Legacy logs alerts also report a pending-resolve state, which platform alerts do not have.
type TimelineState = PlatformAlertStateApi | 'pending_resolve'

type AlertStateInterval = Omit<PlatformAlertStateIntervalApi, 'state'> & { state: TimelineState }

const STATE_LABELS: Record<TimelineState, string> = { ...STATUS_LABELS, pending_resolve: 'Resolving' }

const STATE_BG: Record<TimelineState, string> = {
    [PlatformAlertStateApi.NotFiring]: 'bg-success',
    [PlatformAlertStateApi.Firing]: 'bg-danger',
    [PlatformAlertStateApi.NoData]: 'bg-warning-dark',
    pending_resolve: 'bg-warning',
    [PlatformAlertStateApi.Errored]: 'bg-warning',
    [PlatformAlertStateApi.Snoozed]: 'bg-muted',
    [PlatformAlertStateApi.Broken]: 'bg-danger-highlight',
}

function bgForInterval(state: TimelineState, enabled: boolean): string {
    if (!enabled) {
        return 'bg-surface-tertiary'
    }
    return STATE_BG[state] ?? 'bg-muted'
}

// Quill's status tokens are pale tints, so a solid segment uses the strong `-foreground` color, as quill's Dot does.
const QUILL_STATE_BG: Record<TimelineState, string> = {
    [PlatformAlertStateApi.NotFiring]: 'bg-success-foreground',
    [PlatformAlertStateApi.Firing]: 'bg-destructive-foreground',
    [PlatformAlertStateApi.NoData]: 'bg-muted-foreground',
    pending_resolve: 'bg-warning-foreground',
    [PlatformAlertStateApi.Errored]: 'bg-warning-foreground',
    [PlatformAlertStateApi.Snoozed]: 'bg-muted-foreground',
    [PlatformAlertStateApi.Broken]: 'bg-destructive',
}

function quillBgForInterval(state: TimelineState, enabled: boolean): string {
    if (!enabled) {
        return 'bg-muted'
    }
    return QUILL_STATE_BG[state] ?? 'bg-muted-foreground'
}

interface TimelineTone {
    bgForInterval: (state: TimelineState, enabled: boolean) => string
    empty: string
    bar: string
    hairline: string
    hairlineSnapped: string
    tooltip: string
    muted: string
    axis: string
}

const LEMON_TONE: TimelineTone = {
    bgForInterval,
    empty: 'bg-surface-tertiary rounded-xs',
    bar: 'flex h-full w-full overflow-hidden rounded-xs border border-primary',
    hairline: 'w-px bg-text-3000/60',
    hairlineSnapped: 'w-0.5 bg-text-3000',
    tooltip:
        'fixed whitespace-nowrap pointer-events-none text-xs px-1.5 py-0.5 rounded-xs bg-surface-primary border border-primary shadow-md',
    muted: 'text-muted',
    axis: 'text-xs text-muted font-mono',
}

const QUILL_TONE: TimelineTone = {
    bgForInterval: quillBgForInterval,
    empty: 'bg-muted rounded-xs',
    bar: 'flex h-full w-full overflow-hidden rounded-xs border border-border',
    hairline: 'w-px bg-foreground/60',
    hairlineSnapped: 'w-0.5 bg-foreground',
    tooltip:
        'fixed whitespace-nowrap pointer-events-none text-xs px-1.5 py-0.5 rounded-xs bg-background text-foreground border border-border shadow-md',
    muted: 'text-muted-foreground',
    axis: 'text-xs text-muted-foreground font-mono',
}

function labelForInterval(state: TimelineState, enabled: boolean): string {
    if (!enabled) {
        return STATUS_LABELS.disabled
    }
    return STATE_LABELS[state] ?? state
}

interface HoverState {
    barLeft: number
    barTop: number
    barX: number
}

export interface PlatformAlertStateTimelineProps {
    timeline: readonly AlertStateInterval[] | undefined
    className?: string
    // Render a time axis below the bar — HH:mm labels at a responsive hour granularity,
    // falling back to the start and end times when the bar is too narrow for more labels.
    showAxis?: boolean
}

export function PlatformAlertStateTimeline({
    timeline,
    className,
    showAxis = false,
}: PlatformAlertStateTimelineProps): JSX.Element | null {
    const containerRef = useRef<HTMLDivElement>(null)
    const segmentRefs = useRef<(HTMLDivElement | null)[]>([])
    const { width: measuredWidth = 0 } = useResizeObserver<HTMLDivElement>({ ref: containerRef })
    const [hover, setHover] = useState<HoverState | null>(null)
    const [measuredEdges, setMeasuredEdges] = useState<number[] | null>(null)
    const quillSurface = useQuillSurface()
    const tone = quillSurface ? QUILL_TONE : LEMON_TONE

    // Parse ISO timestamps once per timeline — used by every layout and hover memo.
    const intervalMs = useMemo(() => {
        if (!timeline) {
            return []
        }
        return timeline.map((i) => ({ startMs: dayjs(i.start).valueOf(), endMs: dayjs(i.end).valueOf() }))
    }, [timeline])

    const bounds = useMemo(() => {
        if (!intervalMs.length) {
            return null
        }
        const startMs = intervalMs[0].startMs
        const endMs = intervalMs[intervalMs.length - 1].endMs
        return { startMs, endMs, durationMs: Math.max(endMs - startMs, 1) }
    }, [intervalMs])

    // Read actual rendered segment positions directly from the DOM — keeps the hairline
    // locked to the visible boundaries even if the browser's flex + min-width layout
    // differs by a subpixel from what we'd compute in JS.
    useLayoutEffect(() => {
        if (!intervalMs.length || !containerRef.current || measuredWidth === 0) {
            setMeasuredEdges(null)
            return
        }
        const containerLeft = containerRef.current.getBoundingClientRect().left
        const edges: number[] = [0]
        for (let i = 0; i < intervalMs.length; i++) {
            const seg = segmentRefs.current[i]
            if (!seg) {
                return
            }
            edges.push(seg.getBoundingClientRect().right - containerLeft)
        }
        setMeasuredEdges(edges)
    }, [intervalMs, measuredWidth])

    const axisTicks = useMemo(() => {
        if (!showAxis || !bounds || measuredWidth === 0) {
            return null
        }
        const idealLabels = Math.floor(measuredWidth / PX_PER_AXIS_LABEL)
        if (idealLabels < 2) {
            return null
        }
        let chosenStep = AXIS_HOUR_STEPS[AXIS_HOUR_STEPS.length - 1]
        for (const step of AXIS_HOUR_STEPS) {
            if (24 / step + 1 <= idealLabels) {
                chosenStep = step
                break
            }
        }
        const clockTicks: { ts: number; ratio: number }[] = []
        let cursor = dayjs(bounds.endMs).startOf('hour')
        while (cursor.valueOf() >= bounds.startMs) {
            const ratio = (cursor.valueOf() - bounds.startMs) / bounds.durationMs
            if (ratio > 0 && ratio < 1) {
                clockTicks.push({ ts: cursor.valueOf(), ratio })
            }
            cursor = cursor.subtract(chosenStep, 'hour')
        }
        const collisionRatio = PX_PER_AXIS_LABEL / measuredWidth
        const middle = clockTicks.filter((t) => t.ratio > collisionRatio && t.ratio < 1 - collisionRatio)
        middle.reverse()
        return [{ ts: bounds.startMs, ratio: 0 }, ...middle, { ts: bounds.endMs, ratio: 1 }]
    }, [showAxis, bounds, measuredWidth])

    const hoverInfo = useMemo(() => {
        if (!hover || !bounds || !intervalMs.length || !measuredEdges) {
            return null
        }

        let cursorIdx = intervalMs.length - 1
        for (let i = 0; i < intervalMs.length; i++) {
            if (hover.barX >= measuredEdges[i] && hover.barX < measuredEdges[i + 1]) {
                cursorIdx = i
                break
            }
        }

        let snappedIdx = -1
        let bestDeltaPx = SNAP_THRESHOLD_PX
        for (let i = 1; i < intervalMs.length; i++) {
            const delta = Math.abs(measuredEdges[i] - hover.barX)
            if (delta < bestDeltaPx) {
                bestDeltaPx = delta
                snappedIdx = i
            }
        }

        if (snappedIdx >= 0) {
            return {
                ts: intervalMs[snappedIdx].startMs,
                interval: timeline![snappedIdx],
                previousInterval: timeline![snappedIdx - 1] ?? null,
                snapped: true,
                hairlineX: measuredEdges[snappedIdx],
            }
        }

        const { startMs, endMs } = intervalMs[cursorIdx]
        const intervalPxStart = measuredEdges[cursorIdx]
        const intervalPxWidth = Math.max(measuredEdges[cursorIdx + 1] - intervalPxStart, 1)
        const rawMs = startMs + ((hover.barX - intervalPxStart) / intervalPxWidth) * (endMs - startMs)

        return {
            ts: rawMs,
            interval: timeline![cursorIdx],
            previousInterval: null,
            snapped: false,
            hairlineX: hover.barX,
        }
    }, [hover, bounds, intervalMs, measuredEdges, timeline])

    if (!timeline || timeline.length === 0 || !bounds) {
        return <div className={cn(tone.empty, className)} />
    }

    const handleMouseMove = (e: React.MouseEvent<HTMLDivElement>): void => {
        const rect = e.currentTarget.getBoundingClientRect()
        const barX = e.clientX - rect.left
        setHover((prev) => {
            // Re-renders only when the integer pixel position changes — sub-pixel jitter
            // and repeat events at the same x are ignored.
            if (prev && Math.round(prev.barX) === Math.round(barX) && prev.barLeft === rect.left) {
                return prev
            }
            return { barLeft: rect.left, barTop: rect.top, barX }
        })
    }

    const handleMouseLeave = (): void => setHover(null)

    const tz = shortTimeZone()
    const tzSuffix = tz ? ` ${tz}` : ''
    const tooltipClientX = hover && hoverInfo ? hover.barLeft + hoverInfo.hairlineX : 0

    // A flapping alert has more intervals than the bar has room for at the minimum, and forcing it
    // would push the newest ones, the current state among them, out of view.
    const minIntervalPx = measuredWidth - BAR_BORDER_PX * 2 >= timeline.length * MIN_INTERVAL_PX ? MIN_INTERVAL_PX : 0

    const bar = (
        <div
            ref={containerRef}
            className={cn('relative', className)}
            onMouseMove={handleMouseMove}
            onMouseLeave={handleMouseLeave}
        >
            <div className={tone.bar}>
                {timeline.map((interval, idx) => {
                    const flex = Math.max(intervalMs[idx].endMs - intervalMs[idx].startMs, 0)
                    return (
                        <div
                            key={idx}
                            ref={(el) => {
                                segmentRefs.current[idx] = el
                            }}
                            className={cn('h-full', tone.bgForInterval(interval.state, interval.enabled))}
                            // eslint-disable-next-line react/forbid-dom-props
                            style={{ flex: `${flex} 0 0`, minWidth: minIntervalPx }}
                        />
                    )
                })}
            </div>
            {hover && hoverInfo && (
                <div
                    className={cn(
                        'absolute inset-y-0 pointer-events-none',
                        hoverInfo.snapped ? tone.hairlineSnapped : tone.hairline
                    )}
                    // eslint-disable-next-line react/forbid-dom-props
                    style={{ left: hoverInfo.hairlineX }}
                />
            )}
            {hover &&
                hoverInfo &&
                createPortal(
                    <div
                        className={tone.tooltip}
                        // Portaled to the body, so it sits outside any quill subtree and has to opt in to its tokens.
                        data-quill={quillSurface || undefined}
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{
                            left: tooltipClientX,
                            top: hover.barTop - 8,
                            transform: 'translate(-50%, -100%)',
                            zIndex: 99999,
                        }}
                    >
                        <span className="font-mono mr-1.5">
                            {dayjs(hoverInfo.ts).format('HH:mm')}
                            {tzSuffix}
                        </span>
                        {hoverInfo.snapped && hoverInfo.previousInterval ? (
                            <span>
                                <span className={tone.muted}>
                                    {labelForInterval(
                                        hoverInfo.previousInterval.state,
                                        hoverInfo.previousInterval.enabled
                                    )}
                                </span>
                                <span className={cn('mx-1', tone.muted)}>→</span>
                                <span className="font-semibold">
                                    {labelForInterval(hoverInfo.interval.state, hoverInfo.interval.enabled)}
                                </span>
                            </span>
                        ) : (
                            <span className="font-semibold">
                                {labelForInterval(hoverInfo.interval.state, hoverInfo.interval.enabled)}
                            </span>
                        )}
                    </div>,
                    document.body
                )}
        </div>
    )

    if (!showAxis) {
        return bar
    }

    return (
        <div className="flex flex-col gap-1">
            {bar}
            {axisTicks && axisTicks.length >= 2 ? (
                <div className={cn('relative h-4', tone.axis)}>
                    {axisTicks.map((t) => {
                        const transform =
                            t.ratio < 0.04 ? 'translateX(0)' : t.ratio > 0.96 ? 'translateX(-100%)' : 'translateX(-50%)'
                        return (
                            <span
                                key={t.ts}
                                className="absolute top-0"
                                // eslint-disable-next-line react/forbid-dom-props
                                style={{ left: `${t.ratio * 100}%`, transform }}
                            >
                                <AxisTime time={t.ts} />
                            </span>
                        )
                    })}
                </div>
            ) : bounds ? (
                <div className={cn('flex justify-between', tone.axis)}>
                    <AxisTime time={bounds.startMs} />
                    <AxisTime time={bounds.endMs} />
                </div>
            ) : null}
        </div>
    )
}

// Exact times only: a relative label such as "24h ago" stops being true while the page stays open.
function AxisTime({ time }: { time: number }): JSX.Element {
    return <TZLabel time={dayjs(time)} formatDate="HH:mm" formatTime="" timestampStyle="absolute" />
}
