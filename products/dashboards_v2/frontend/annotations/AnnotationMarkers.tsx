import './AnnotationMarkers.css'

import clsx from 'clsx'
import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { IconPencil, IconPlusSmall, IconTrash } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'
import { computeVisibleXLabels, useChartLayout, useResolvedChartTheme } from '@posthog/quill-charts'

import { QuillAnnotationsPopover } from 'lib/components/AnnotationsOverlay/QuillAnnotationsPopover'
import { useAnnotationPopoverHover } from 'lib/components/AnnotationsOverlay/useAnnotationPopoverHover'
import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { dayjs } from 'lib/dayjs'
import { pluralize } from 'lib/utils/strings'

import { PanelHostContext } from '../panels/core/panelHostContext'
import { useAnnotationsContext } from './annotationsContext'
import type { ChartAnnotation } from './annotationSettings'

const COLLAPSED_COUNT = 4

/** Badges closer than this merge into one, as on insights. */
const MIN_BADGE_SPACING_PX = 24

type Bucket = { index: number; annotations: ChartAnnotation[] }

/** A label's instant. A date-only label is a day in the project's timezone, not UTC midnight. */
function labelTime(label: string, timezone: string): number {
    if (label.includes('T')) {
        return Date.parse(label)
    }
    try {
        return dayjs.tz(label, timezone).valueOf()
    } catch {
        return NaN
    }
}

const DAY_MS = 24 * 60 * 60 * 1000

/** Where the last bucket ends: one calendar month or week after its start when the labels step that way. */
function bucketEnd(starts: number[], timezone: string): number {
    const last = starts[starts.length - 1]
    const step = starts.length > 1 ? last - starts[starts.length - 2] : DAY_MS
    const unit = step >= 28 * DAY_MS ? 'month' : step >= 7 * DAY_MS ? 'week' : null
    return unit ? dayjs(last).tz(timezone).add(1, unit).valueOf() : last + step
}

/** Groups annotations by the bucket each falls in. Each label is a bucket's start, so the last ends one step later. */
export function clusterByBucket(labels: string[], annotations: ChartAnnotation[], timezone: string): Bucket[] {
    const starts = labels.map((label) => labelTime(label, timezone))
    if (starts.length === 0 || starts.some(Number.isNaN)) {
        return []
    }
    const end = bucketEnd(starts, timezone)
    const byIndex = new Map<number, ChartAnnotation[]>()
    for (const annotation of annotations) {
        const time = Date.parse(annotation.date)
        if (Number.isNaN(time) || time < starts[0] || time >= end) {
            continue
        }
        let index = starts.length - 1
        while (index > 0 && starts[index] > time) {
            index--
        }
        byIndex.set(index, [...(byIndex.get(index) ?? []), annotation])
    }
    return [...byIndex.entries()].sort(([a], [b]) => a - b).map(([index, list]) => ({ index, annotations: list }))
}

type Cluster = { key: string; first: number; last: number; x: number; annotations: ChartAnnotation[] }

function mergeClose(buckets: (Bucket & { x: number })[]): Cluster[] {
    const clusters: Cluster[] = []
    for (const bucket of buckets) {
        const previous = clusters[clusters.length - 1]
        if (previous && bucket.x - previous.x < MIN_BADGE_SPACING_PX) {
            previous.last = bucket.index
            previous.annotations = [...previous.annotations, ...bucket.annotations]
            continue
        }
        clusters.push({
            key: String(bucket.index),
            first: bucket.index,
            last: bucket.index,
            x: bucket.x,
            annotations: bucket.annotations,
        })
    }
    return clusters
}

function dateFormat(labels: string[]): string {
    const step = labels.length > 1 ? Date.parse(labels[1]) - Date.parse(labels[0]) : Infinity
    return step < 24 * 60 * 60 * 1000 ? 'MMM D, h:mm A' : 'MMM D, YYYY'
}

function singleEmoji(annotations: ChartAnnotation[]): string | null {
    const emojis = new Set(
        annotations.map((annotation) => annotation.emoji).filter((emoji): emoji is string => !!emoji)
    )
    return emojis.size === 1 ? [...emojis][0] : null
}

export function AnnotationMarkers(): JSX.Element | null {
    const context = useAnnotationsContext()
    const { scales, dimensions, labels, axis } = useChartLayout()
    const timezone = useContext(PanelHostContext).timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone
    const inZone = (value: string | number): dayjs.Dayjs => dayjs(value).tz(timezone)
    const [active, setActiveState] = useState<{ key: string; locked: boolean } | null>(null)
    const [expanded, setExpanded] = useState(false)
    const setActive = (next: { key: string; locked: boolean } | null): void => {
        if (next?.key !== active?.key) {
            setExpanded(false)
        }
        setActiveState(next)
    }
    const overlayRef = useRef<HTMLDivElement | null>(null)
    const badgeRefs = useRef(new Map<string, HTMLButtonElement>())
    const close = useCallback(() => setActiveState(null), [])
    const hover = useAnnotationPopoverHover(close)

    const settings = context?.settings
    const shown = !!context && settings?.show !== false
    const annotations = context?.annotations
    const buckets = useMemo(
        () =>
            shown && annotations
                ? clusterByBucket(
                      labels,
                      annotations.filter(
                          (a) => !settings?.scope || settings.scope === 'all' || a.scope === settings.scope
                      ),
                      timezone
                  )
                : [],
        [shown, annotations, settings?.scope, labels, timezone]
    )
    const left = dimensions.plotLeft
    const right = dimensions.plotLeft + dimensions.plotWidth
    const clusters = useMemo(
        () =>
            mergeClose(
                buckets
                    .map((bucket) => ({ ...bucket, x: scales.x(labels[bucket.index]) }))
                    .filter(
                        (bucket): bucket is Bucket & { x: number } =>
                            bucket.x != null && bucket.x >= left && bucket.x <= right
                    )
            ),
        // eslint-disable-next-line react-hooks/exhaustive-deps -- only `scales.x` is read.
        [buckets, scales.x, labels, left, right]
    )
    const onAdd = context?.onAdd
    const ticks = useMemo(() => {
        if (!shown || !onAdd) {
            return []
        }
        return computeVisibleXLabels(labels, (label) => scales.x(label), axis.xTickFormatter)
            .map((tick) => ({ key: `tick-${tick.index}`, index: tick.index, x: scales.x(labels[tick.index]) }))
            .filter(
                (tick): tick is { key: string; index: number; x: number } =>
                    tick.x != null && !clusters.some((cluster) => Math.abs(cluster.x - tick.x!) < MIN_BADGE_SPACING_PX)
            )
        // eslint-disable-next-line react-hooks/exhaustive-deps -- only `scales.x` is read.
    }, [shown, onAdd, labels, scales.x, axis.xTickFormatter, clusters])

    const themeColor = useResolvedChartTheme().colors[0]

    const activeGone =
        !!active &&
        !clusters.some((cluster) => cluster.key === active.key) &&
        !ticks.some((tick) => tick.key === active.key)
    // A refresh or a delete can take away the pinned badge, which must not keep blocking hovers.
    useEffect(() => {
        if (activeGone) {
            setActiveState(null)
        }
    }, [activeGone])

    if (!context || !shown || (clusters.length === 0 && ticks.length === 0)) {
        return null
    }
    const style = settings?.style ?? 'markers'
    const top = dimensions.plotTop
    const bottom = dimensions.plotTop + dimensions.plotHeight
    const format = dateFormat(labels)

    const activeCluster = clusters.find((cluster) => cluster.key === active?.key)
    const activeTick = ticks.find((tick) => tick.key === active?.key)
    // Newest first, so a busy date opens on what just happened.
    const popoverAnnotations = [...(activeCluster?.annotations ?? [])].sort((a, b) => b.date.localeCompare(a.date))
    const shownAnnotations = expanded ? popoverAnnotations : popoverAnnotations.slice(0, COLLAPSED_COUNT)
    const hiddenCount = popoverAnnotations.length - shownAnnotations.length
    const firstIndex = activeCluster?.first ?? activeTick?.index
    const lastIndex = activeCluster?.last ?? activeTick?.index
    const fromDay = firstIndex !== undefined ? inZone(labelTime(labels[firstIndex], timezone)) : null
    const toDay = lastIndex !== undefined ? inZone(labelTime(labels[lastIndex], timezone)) : null
    const titleFormat =
        fromDay?.year() === dayjs().year() && toDay?.year() === dayjs().year() ? format.replace(', YYYY', '') : format
    const from = fromDay?.format(titleFormat) ?? ''
    const to = toDay?.format(titleFormat) ?? ''
    const title = `${pluralize(popoverAnnotations.length, 'annotation')} · ${from === to ? from : `${from} – ${to}`}`
    const anchor = active ? (badgeRefs.current.get(active.key) ?? null) : null

    const badgeHandlers = (key: string): Partial<React.ButtonHTMLAttributes<HTMLButtonElement>> => ({
        onMouseEnter: () => {
            hover.cancel()
            if (!active?.locked) {
                setActive({ key, locked: false })
            }
        },
        onMouseLeave: (event) => {
            if (!active?.locked) {
                hover.start({ x: event.clientX, y: event.clientY })
            }
        },
        onClick: (event) => {
            event.stopPropagation()
            setActive(active?.key === key && active.locked ? null : { key, locked: true })
        },
    })
    const lineFor = (cluster: Cluster): boolean =>
        style === 'lines' || (style === 'hover' && cluster.key === active?.key)
    const setBadgeRef = (key: string) => (element: HTMLButtonElement | null) => {
        if (element) {
            badgeRefs.current.set(key, element)
        } else {
            badgeRefs.current.delete(key)
        }
    }

    return (
        <div
            className="AnnotationMarkers"
            ref={overlayRef}
            style={{ '--annotation-color': themeColor } as React.CSSProperties}
            data-attr="dashboard-v2-annotations"
        >
            {clusters.filter(lineFor).map((cluster) => (
                <div
                    key={`line-${cluster.key}`}
                    className="AnnotationMarkers__line"
                    // eslint-disable-next-line react/forbid-dom-props
                    style={{ left: cluster.x, top, height: bottom - top }}
                />
            ))}
            {ticks.map((tick) => (
                <button
                    key={tick.key}
                    ref={setBadgeRef(tick.key)}
                    type="button"
                    aria-label="Add an annotation"
                    className={clsx(
                        'AnnotationMarkers__badge AnnotationMarkers__badge--add',
                        tick.key === active?.key && 'AnnotationMarkers__badge--active'
                    )}
                    data-hog-charts-interactive-overlay
                    data-attr="dashboard-v2-annotation-add"
                    // eslint-disable-next-line react/forbid-dom-props
                    style={{ left: tick.x, top: bottom }}
                    {...badgeHandlers(tick.key)}
                >
                    <span className="AnnotationMarkers__plus">
                        <IconPlusSmall />
                    </span>
                </button>
            ))}
            {clusters.map((cluster) => {
                const emoji = singleEmoji(cluster.annotations)
                return (
                    <button
                        key={cluster.key}
                        ref={setBadgeRef(cluster.key)}
                        type="button"
                        aria-label={pluralize(cluster.annotations.length, 'annotation')}
                        className={clsx(
                            'AnnotationMarkers__badge',
                            emoji && 'AnnotationMarkers__badge--emoji',
                            cluster.key === active?.key && 'AnnotationMarkers__badge--active'
                        )}
                        data-hog-charts-interactive-overlay
                        data-attr="dashboard-v2-annotation-badge"
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ left: cluster.x, top: bottom }}
                        {...badgeHandlers(cluster.key)}
                    >
                        {emoji ?? cluster.annotations.length}
                    </button>
                )
            })}
            <QuillAnnotationsPopover
                open={!!active && !!anchor}
                anchor={anchor}
                popupRef={hover.popupRef}
                insideRefs={[overlayRef]}
                title={title}
                widthClassName="w-[26rem]"
                locked={!!active?.locked}
                annotationCount={popoverAnnotations.length}
                onClose={() => {
                    hover.cancel()
                    close()
                }}
                onMouseEnter={hover.cancel}
                onMouseLeave={active?.locked ? undefined : hover.leavePopup}
                onAddAnnotation={
                    onAdd && firstIndex !== undefined
                        ? () => onAdd(new Date(labelTime(labels[firstIndex], timezone)).toISOString())
                        : undefined
                }
            >
                <div className="AnnotationRows" role="list">
                    {groupByDay(shownAnnotations, inZone).map(([day, dayAnnotations]) => (
                        <div key={day} role="group" aria-label={day}>
                            <div className="AnnotationRows__day">{day}</div>
                            {dayAnnotations.map((annotation) => {
                                const editable = !annotation.system && annotation.editable !== false
                                return (
                                    <AnnotationRow
                                        key={annotation.id}
                                        annotation={annotation}
                                        time={inZone(annotation.date).format('h:mm A')}
                                        onEdit={
                                            editable && context.onEdit ? () => context.onEdit?.(annotation) : undefined
                                        }
                                        onDelete={
                                            editable && context.onDelete
                                                ? () => context.onDelete?.(annotation)
                                                : undefined
                                        }
                                    />
                                )
                            })}
                        </div>
                    ))}
                    {hiddenCount > 0 && (
                        <Button
                            variant="link"
                            size="sm"
                            className="self-start"
                            data-attr="dashboard-v2-annotations-show-all"
                            onClick={() => setExpanded(true)}
                        >
                            Show all {popoverAnnotations.length}
                        </Button>
                    )}
                </div>
            </QuillAnnotationsPopover>
        </div>
    )
}

function groupByDay(
    annotations: ChartAnnotation[],
    inZone: (value: string) => dayjs.Dayjs
): [string, ChartAnnotation[]][] {
    const days = new Map<string, ChartAnnotation[]>()
    for (const annotation of annotations) {
        const day = inZone(annotation.date).format('MMM D')
        days.set(day, [...(days.get(day) ?? []), annotation])
    }
    return [...days.entries()]
}

const SCOPE_TAGS = { project: 'Project', organization: 'Organization' } as const

function AnnotationRow({
    annotation,
    time,
    onEdit,
    onDelete,
}: {
    annotation: ChartAnnotation
    time: string
    onEdit?: () => void
    onDelete?: () => void
}): JSX.Element {
    const [open, setOpen] = useState(false)
    // Keeps the full text laid out until the collapse transition ends, so the ellipsis doesn't snap in early.
    const [collapsing, setCollapsing] = useState(false)
    const [clamped, setClamped] = useState(false)
    const [fullHeight, setFullHeight] = useState<number>()
    const contentRef = useRef<HTMLSpanElement>(null)
    useLayoutEffect(() => {
        const el = contentRef.current
        if (el && !open && !collapsing) {
            setClamped(el.scrollHeight > el.clientHeight)
            setFullHeight(el.scrollHeight)
        }
    }, [annotation.content, open, collapsing])
    const byline = annotation.author && !annotation.system ? annotation.author : null
    return (
        <div
            className={clsx('AnnotationRow', (open || collapsing) && 'AnnotationRow--open')}
            role="listitem"
            data-attr="dashboard-v2-annotation-row"
        >
            <span className="AnnotationRow__body">
                <span
                    ref={contentRef}
                    className="AnnotationRow__content"
                    style={open && fullHeight ? { maxHeight: fullHeight } : undefined}
                    onTransitionEnd={() => setCollapsing(false)}
                >
                    {annotation.emoji && <span className="AnnotationRow__emoji">{annotation.emoji}</span>}
                    {annotation.content}
                </span>
                {(clamped || open) && (
                    <button
                        type="button"
                        className="AnnotationRow__more"
                        aria-expanded={open}
                        data-attr="dashboard-v2-annotation-row-toggle"
                        onClick={() => {
                            setCollapsing(open)
                            setOpen(!open)
                        }}
                    >
                        {open ? 'Show less' : 'Show more'}
                    </button>
                )}
            </span>
            {(onEdit || onDelete) && (
                <span className="AnnotationRow__actions">
                    {onEdit && (
                        <Button size="icon-xs" aria-label="Edit this annotation" onClick={onEdit}>
                            <IconPencil />
                        </Button>
                    )}
                    {onDelete && (
                        <Button size="icon-xs" aria-label="Delete this annotation" onClick={onDelete}>
                            <IconTrash />
                        </Button>
                    )}
                </span>
            )}
            <span className="AnnotationRow__details">
                <span className="AnnotationRow__meta">
                    {byline && <QuillPersonAvatar name={byline.name} email={byline.email} size="xs" />}
                    {byline && (
                        <span className="ph-no-capture AnnotationRow__byline">
                            {byline.label}
                            {open && annotation.createdAt ? ` · added ${annotation.createdAt}` : ''}
                        </span>
                    )}
                    <span className="AnnotationRow__when">
                        {annotation.system ? (
                            <Badge variant="warning">PostHog</Badge>
                        ) : (
                            <Badge variant={annotation.scope === 'organization' ? 'completed' : 'info'}>
                                {SCOPE_TAGS[annotation.scope]}
                            </Badge>
                        )}
                        <span className="AnnotationRow__time">{time}</span>
                    </span>
                </span>
            </span>
        </div>
    )
}
