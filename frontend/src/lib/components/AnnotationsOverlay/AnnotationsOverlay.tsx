import './AnnotationsOverlay.scss'

import { BindLogic, useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import React, { Suspense, useEffect, useRef, useState } from 'react'

import { IconPencil, IconPlusSmall, IconTrash } from '@posthog/icons'

import { LazyTextContent } from 'lib/components/RichContentEditor/LazyRichContent'
import { dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { useKeepMountedWhileOpen } from 'lib/hooks/useKeepMountedWhileOpen'
import { LemonBadge } from 'lib/lemon-ui/LemonBadge/LemonBadge'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { Popover } from 'lib/lemon-ui/Popover/Popover'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { humanFriendlyDetailedTime } from 'lib/utils/datetime'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { fullName, pluralize } from 'lib/utils/strings'
import { shortTimeZone } from 'lib/utils/timezones'
import { insightLogic } from 'scenes/insights/insightLogic'
import { userLogic } from 'scenes/userLogic'

import { annotationsModel } from '~/models/annotationsModel'
import type { TrendsFilter } from '~/queries/schema/schema-general'
import { AnnotationType, DatedAnnotationType, IntervalType } from '~/types'

import { annotationModalLogic, annotationScopeToName } from 'products/annotations/frontend/logics/annotationModalLogic'

import { AnnotationsOverlayLogicProps, annotationsOverlayLogic } from './annotationsOverlayLogic'
import { QuillAnnotationCard } from './QuillAnnotationCard'
import { QuillAnnotationsPopover } from './QuillAnnotationsPopover'
import { useAnnotationPopoverHover } from './useAnnotationPopoverHover'
import { AnnotationsChartGeometry, useAnnotationsPositioning } from './useAnnotationsPositioning'

// The modal carries a markdown editor, which a chart needs only once someone adds or edits an annotation.
const AnnotationModal = lazyWithRetry(() =>
    import('products/annotations/frontend/components/AnnotationModal').then((m) => ({ default: m.AnnotationModal }))
)

const MIN_BADGE_SPACING_PX = 24
/** Clusters anchor on their starting badge (leftPx) so a chain of near-adjacent badges
 *  can't keep absorbing each other into one oversized cluster spanning a wide date range. */
const MAX_CLUSTER_WIDTH_PX = 17
const EMPTY_ANNOTATIONS: DatedAnnotationType[] = []

const GROUPING_UNIT_TO_HUMAN_DAYJS_FORMAT: Record<IntervalType, string> = {
    second: 'MMMM D, YYYY H:mm:ss',
    minute: 'MMMM D, YYYY H:mm:00',
    hour: 'MMMM D, YYYY H:00',
    day: 'MMMM D, YYYY',
    week: 'MMMM D, YYYY',
    month: 'MMMM D, YYYY',
    quarter: 'MMMM D, YYYY',
    year: 'MMMM D, YYYY',
}

interface AnnotationBadgeCluster {
    date: dayjs.Dayjs
    dateRange: [dayjs.Dayjs, dayjs.Dayjs]
    annotations: DatedAnnotationType[]
    leftPx: number
    rightPx: number
}

function getInterpolatedDataPointX(dataIndex: number, getDataPointX: (index: number) => number | null): number | null {
    const floor = Math.floor(dataIndex)
    const fraction = dataIndex - floor
    const xFloor = getDataPointX(floor)
    if (xFloor === null) {
        return null
    }
    if (fraction === 0) {
        return xFloor
    }
    const xNext = getDataPointX(floor + 1)
    return xNext !== null ? xFloor + fraction * (xNext - xFloor) : xFloor
}

export interface AnnotationsOverlayProps {
    insightNumericId: AnnotationsOverlayLogicProps['insightNumericId']
    dates: string[]
    geometry: AnnotationsChartGeometry
    chartWidth: number
    /** Forwarded to the kea logic key so multiple overlays on the same insight don't
     *  collide. Used by compare-against-previous bar charts to show one overlay per period. */
    kind?: string
    annotationsScope?: AnnotationsOverlayLogicProps['annotationsScope']
    annotationsStyle?: TrendsFilter['annotationsStyle']
}

interface AnnotationsOverlayCSSProperties extends React.CSSProperties {
    '--annotations-overlay-chart-area-left': `${string}px`
    '--annotations-overlay-chart-area-height': `${string}px`
    '--annotations-overlay-chart-width': `${string}px`
    '--annotations-overlay-plot-height': `${string}px`
}

function getReferenceLineClusters(
    clusters: AnnotationBadgeCluster[],
    annotationsStyle: AnnotationsOverlayProps['annotationsStyle'],
    activeDateKey: string | undefined
): AnnotationBadgeCluster[] {
    if (annotationsStyle === 'lines') {
        return clusters
    }
    if (annotationsStyle === 'hover') {
        return clusters.filter((c) => c.date.toISOString() === activeDateKey)
    }
    return []
}

export const AnnotationsOverlay = React.memo(function AnnotationsOverlay({
    geometry,
    chartWidth,
    dates,
    insightNumericId,
    kind,
    annotationsScope,
    annotationsStyle,
}: AnnotationsOverlayProps): JSX.Element {
    const { insightProps } = useValues(insightLogic)
    const referenceLinesEnabled = useFeatureFlag('PRODUCT_ANALYTICS_ANNOTATION_REFERENCE_LINES')
    const { tickIntervalPx, firstTickLeftPx, getDataPointX } = useAnnotationsPositioning(geometry)

    // Memoize ticks by value to prevent unnecessary kea selector cascades.
    // The tick array is the same object between renders while the chart's layout is unchanged,
    // but .map() would create new references every render, causing all downstream selectors
    // (tickDates → dateRange → relevantAnnotations → groupedAnnotations) to recompute
    // unnecessarily.
    const prevTicksRef = useRef<{ value: number }[]>([])
    const currentChartTicks = geometry.xTicks
    if (
        prevTicksRef.current.length !== currentChartTicks.length ||
        prevTicksRef.current.some((t, i) => t.value !== currentChartTicks[i]?.value)
    ) {
        prevTicksRef.current = currentChartTicks.map(({ value }) => ({ value }))
    }

    const annotationsOverlayLogicProps: AnnotationsOverlayLogicProps = {
        ...insightProps,
        dashboardId: insightProps.dashboardId,
        insightNumericId,
        dates,
        ticks: prevTicksRef.current,
        kind,
        annotationsScope,
    }
    const logic = annotationsOverlayLogic(annotationsOverlayLogicProps)
    const { activeDate, isPopoverShown, tickDates, annotationBadgeDataIndices, groupedAnnotations, readOnly } =
        useValues(logic)
    const { closePopover, deactivateDate } = useActions(logic)
    const { closeModal } = useActions(annotationModalLogic)
    const { isModalOpen } = useValues(annotationModalLogic)
    // Grace-extended so the modal's exit animation finishes before its lazy subtree unmounts.
    const shouldRenderAnnotationModal = useKeepMountedWhileOpen(isModalOpen)
    const hover = useAnnotationPopoverHover(deactivateDate)

    useEffect(() => {
        return () => {
            closePopover()
            closeModal()
        }
    }, [closePopover, closeModal])

    const overlayRef = useRef<HTMLDivElement | null>(null)
    const modalContentRef = useRef<HTMLDivElement | null>(null)
    const modalOverlayRef = useRef<HTMLDivElement | null>(null)
    const badgeRefs = useRef<Map<string, HTMLButtonElement>>(new Map())
    const chartAreaLeft = geometry.plotLeft

    const clusters = React.useMemo<AnnotationBadgeCluster[]>(() => {
        const positioned = annotationBadgeDataIndices
            .map(({ dateKey, date, dataIndex }) => {
                const absoluteX = getInterpolatedDataPointX(dataIndex, getDataPointX)
                if (absoluteX === null) {
                    return null
                }
                return {
                    date,
                    leftPx: absoluteX - chartAreaLeft,
                    annotations: groupedAnnotations[dateKey] || [],
                }
            })
            .filter((b): b is NonNullable<typeof b> => b !== null)
            .sort((a, b) => a.leftPx - b.leftPx)

        const out: AnnotationBadgeCluster[] = []
        for (const badge of positioned) {
            const last = out[out.length - 1]
            if (last && badge.leftPx - last.leftPx < MAX_CLUSTER_WIDTH_PX) {
                last.annotations = [...last.annotations, ...badge.annotations]
                last.dateRange = [last.dateRange[0], badge.date]
                last.rightPx = badge.leftPx
            } else {
                out.push({
                    date: badge.date,
                    dateRange: [badge.date, badge.date],
                    annotations: badge.annotations,
                    leftPx: badge.leftPx,
                    rightPx: badge.leftPx,
                })
            }
        }
        return out
    }, [annotationBadgeDataIndices, getDataPointX, chartAreaLeft, groupedAnnotations])

    const clusterByKey = React.useMemo(() => {
        const m = new Map<string, AnnotationBadgeCluster>()
        clusters.forEach((c) => m.set(c.date.toISOString(), c))
        return m
    }, [clusters])

    const referenceLineClusters = getReferenceLineClusters(
        clusters,
        annotationsStyle,
        isPopoverShown ? activeDate?.toISOString() : undefined
    )

    const activeBadgeElement = activeDate ? badgeRefs.current.get(activeDate.toISOString()) : undefined
    const activeCluster = activeDate ? clusterByKey.get(activeDate.toISOString()) : undefined

    return (
        <BindLogic logic={annotationsOverlayLogic} props={annotationsOverlayLogicProps}>
            <div
                className="AnnotationsOverlay"
                // eslint-disable-next-line react/forbid-dom-props
                style={
                    {
                        '--annotations-overlay-chart-area-left': `${chartAreaLeft}px`,
                        '--annotations-overlay-chart-area-height': `${geometry.plotBottom}px`,
                        '--annotations-overlay-chart-width': `${chartWidth}px`,
                        '--annotations-overlay-plot-height': `${geometry.plotBottom - geometry.plotTop}px`,
                    } as AnnotationsOverlayCSSProperties
                }
                ref={overlayRef}
            >
                {referenceLinesEnabled &&
                    referenceLineClusters.map((cluster) => (
                        <div
                            key={`line-${cluster.date.toISOString()}`}
                            className="AnnotationsReferenceLine"
                            // eslint-disable-next-line react/forbid-dom-props
                            style={{ marginLeft: cluster.leftPx }}
                        />
                    ))}
                {/* Tick badges are only targets for adding an annotation. */}
                {(readOnly ? [] : tickDates).map((date, index) => {
                    const leftPx = index * tickIntervalPx + firstTickLeftPx - chartAreaLeft
                    // Strict `<` on both sides mirrors the cluster merge criterion so the
                    // suppression zone matches the merge zone exactly (no boundary gap).
                    const overlapsCluster = clusters.some(
                        (c) => leftPx - c.leftPx > -MIN_BADGE_SPACING_PX && leftPx - c.rightPx < MIN_BADGE_SPACING_PX
                    )
                    if (overlapsCluster) {
                        return null
                    }
                    return (
                        <AnnotationsBadge
                            key={`tick-${date.toISOString()}`}
                            date={date}
                            leftPx={leftPx}
                            widthPx={tickIntervalPx}
                            annotations={EMPTY_ANNOTATIONS}
                            badgeRefs={badgeRefs}
                            onMouseEnter={hover.cancel}
                            onMouseLeave={hover.start}
                        />
                    )
                })}
                {clusters.map((cluster) => (
                    <AnnotationsBadge
                        key={`cluster-${cluster.date.toISOString()}`}
                        date={cluster.date}
                        leftPx={cluster.leftPx}
                        widthPx={MIN_BADGE_SPACING_PX}
                        annotations={cluster.annotations}
                        badgeRefs={badgeRefs}
                        onMouseEnter={hover.cancel}
                        onMouseLeave={hover.start}
                    />
                ))}
                {activeBadgeElement && (
                    <AnnotationsPopover
                        overlayRefs={[overlayRef, modalContentRef, modalOverlayRef]}
                        badgeElement={activeBadgeElement}
                        cluster={activeCluster}
                        hover={hover}
                    />
                )}
                {shouldRenderAnnotationModal ? (
                    <Suspense fallback={null}>
                        <AnnotationModal
                            contentRef={(el) => (modalContentRef.current = el)}
                            overlayRef={(el) => (modalOverlayRef.current = el)}
                        />
                    </Suspense>
                ) : null}
            </div>
        </BindLogic>
    )
})

interface AnnotationsBadgeProps {
    date: dayjs.Dayjs
    leftPx: number
    /** Tick add-targets use the full tick interval; cluster badges use a narrow width so
     *  adjacent badges don't swallow each other's clicks. */
    widthPx: number
    annotations: DatedAnnotationType[]
    badgeRefs: React.MutableRefObject<Map<string, HTMLButtonElement>>
    onMouseEnter: () => void
    onMouseLeave: (point: { x: number; y: number }) => void
}

interface AnnotationsBadgeCSSProperties extends React.CSSProperties {
    '--annotations-badge-left': string
    '--annotations-badge-width': string
    '--annotations-badge-scale': number
}

const AnnotationsBadge = React.memo(function AnnotationsBadgeRaw({
    date,
    leftPx,
    widthPx,
    annotations,
    badgeRefs,
    onMouseEnter,
    onMouseLeave,
}: AnnotationsBadgeProps): JSX.Element {
    const { isDateLocked, activeDate, isPopoverShown } = useValues(annotationsOverlayLogic)
    const { activateDate, lockDate, unlockDate } = useActions(annotationsOverlayLogic)

    const [hovered, setHovered] = useState(false)
    const buttonRef = useRef<HTMLButtonElement>(null)
    const dateKey = date.toISOString()

    useEffect(() => {
        const el = buttonRef.current
        if (el) {
            badgeRefs.current.set(dateKey, el)
        }
        return () => {
            badgeRefs.current.delete(dateKey)
        }
    }, [dateKey, badgeRefs])

    const active = activeDate?.valueOf() === date.valueOf() && isPopoverShown
    const shown = active || hovered || annotations.length > 0

    // Surface an emoji in place of the count badge when the annotations in this bucket
    // share exactly one emoji — regardless of which annotation carries it or how many do.
    // More than one distinct emoji (multiple options) falls back to the count badge.
    const distinctEmojis = Array.from(
        new Set(annotations.map((annotation) => annotation.emoji).filter((emoji): emoji is string => !!emoji))
    )
    const singleEmoji = distinctEmojis.length === 1 ? distinctEmojis[0] : null

    return (
        <button
            ref={buttonRef}
            className="AnnotationsBadge"
            // eslint-disable-next-line react/forbid-dom-props
            style={
                {
                    '--annotations-badge-left': `${leftPx}px`,
                    '--annotations-badge-width': `${widthPx}px`,
                    '--annotations-badge-scale': shown ? 1 : 0,
                } as AnnotationsBadgeCSSProperties
            }
            onMouseEnter={() => {
                setHovered(true)
                onMouseEnter()
                if (!isDateLocked) {
                    activateDate(date)
                }
            }}
            onMouseLeave={(event) => {
                setHovered(false)
                if (!isDateLocked) {
                    onMouseLeave({ x: event.clientX, y: event.clientY })
                }
            }}
            onClick={!isDateLocked ? lockDate : active ? unlockDate : () => activateDate(date)}
        >
            {annotations.length ? (
                singleEmoji ? (
                    <LemonBadge
                        content={singleEmoji}
                        status="data"
                        size="small"
                        active={active && isDateLocked}
                        className="AnnotationsBadge__emoji"
                    />
                ) : (
                    <LemonBadge.Number
                        count={annotations.length}
                        status="data"
                        size="small"
                        active={active && isDateLocked}
                    />
                )
            ) : (
                <LemonBadge content={<IconPlusSmall />} status="data" size="small" active={active && isDateLocked} />
            )}
        </button>
    )
})

function AnnotationsPopover({
    overlayRefs,
    badgeElement,
    cluster,
    hover,
}: {
    overlayRefs: React.MutableRefObject<HTMLDivElement | null>[]
    badgeElement: HTMLButtonElement | null
    cluster: AnnotationBadgeCluster | undefined
    hover: ReturnType<typeof useAnnotationPopoverHover>
}): JSX.Element {
    const { activeDate, groupingUnit, isDateLocked, insightId, isPopoverShown, annotationsOverlayProps, readOnly } =
        useValues(annotationsOverlayLogic)
    const { closePopover } = useActions(annotationsOverlayLogic)
    const { openModalToCreateAnnotation } = useActions(annotationModalLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const handleClose = (): void => {
        hover.cancel()
        closePopover()
    }

    const popoverAnnotations = cluster?.annotations ?? []

    // Capture event when popup is shown with a system annotation
    useEffect(() => {
        if (
            isPopoverShown &&
            popoverAnnotations.some((annotation: AnnotationType) => annotation.id === -1 || annotation.id === -2)
        ) {
            posthog.capture('person_property_incident_annotation_viewed', {
                annotation_count: popoverAnnotations.length,
                has_system_annotation: true,
            })
        }
    }, [isPopoverShown, popoverAnnotations])

    const titleDate = (() => {
        if (!cluster) {
            return activeDate?.format(GROUPING_UNIT_TO_HUMAN_DAYJS_FORMAT[groupingUnit])
        }
        const [from, to] = cluster.dateRange
        const format = GROUPING_UNIT_TO_HUMAN_DAYJS_FORMAT[groupingUnit]
        if (from.valueOf() === to.valueOf()) {
            return from.format(format)
        }
        return `${from.format(format)} – ${to.format(format)}`
    })()
    const title = `${pluralize(popoverAnnotations.length, 'annotation')} • ${titleDate}`
    const handleAddAnnotation = (): void =>
        openModalToCreateAnnotation(activeDate, insightId, annotationsOverlayProps.dashboardId)

    if (todayRailNav) {
        return (
            <QuillAnnotationsPopover
                open={isPopoverShown}
                anchor={badgeElement}
                popupRef={hover.popupRef}
                insideRefs={overlayRefs}
                title={title}
                locked={isDateLocked}
                annotationCount={popoverAnnotations.length}
                onClose={handleClose}
                onMouseEnter={hover.cancel}
                onMouseLeave={isDateLocked ? undefined : hover.leavePopup}
                onAddAnnotation={readOnly ? undefined : handleAddAnnotation}
            >
                {popoverAnnotations.map((annotation) => (
                    <AnnotationCard key={annotation.id} annotation={annotation} />
                ))}
            </QuillAnnotationsPopover>
        )
    }

    return (
        <Popover
            additionalRefs={overlayRefs}
            className="AnnotationsPopover"
            placement="top"
            fallbackPlacements={['top-end', 'top-start']}
            referenceElement={badgeElement}
            floatingRef={hover.popupRef}
            visible={isPopoverShown}
            onClickOutside={handleClose}
            onMouseEnterInside={hover.cancel}
            onMouseLeaveInside={isDateLocked ? undefined : hover.leavePopup}
            showArrow
            padded={false}
            overflowHidden
            overlay={
                <LemonModal
                    inline
                    title={title}
                    footer={
                        readOnly ? undefined : (
                            <LemonButton type="primary" onClick={handleAddAnnotation} disabled={!isDateLocked}>
                                Add annotation
                            </LemonButton>
                        )
                    }
                    closable={isDateLocked}
                    onClose={handleClose}
                    width="var(--annotations-popover-width)"
                >
                    {popoverAnnotations.length > 0 ? (
                        <ul className="flex flex-col gap-2 w-full">
                            {popoverAnnotations.map((annotation) => (
                                <AnnotationCard key={annotation.id} annotation={annotation} />
                            ))}
                        </ul>
                    ) : (
                        'There are no annotations in this period.'
                    )}
                </LemonModal>
            }
        />
    )
}

function AnnotationCard({ annotation }: { annotation: AnnotationType }): JSX.Element {
    const { insightId, timezone, annotationsOverlayProps, readOnly } = useValues(annotationsOverlayLogic)
    const { deleteAnnotation } = useActions(annotationsModel)
    const { openModalToEditAnnotation } = useActions(annotationModalLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { user: currentUser } = useValues(userLogic)

    const isSystemAnnotation = annotation.id === -1 || annotation.id === -2
    const heading = `${annotation.date_marker?.format('MMM DD, YYYY h:mm A')} (${shortTimeZone(timezone)}) – ${
        annotationScopeToName[annotation.scope]
    }-level`
    const author =
        annotation.creation_type === 'GIT' ? { first_name: 'GitHub automation' } : (annotation.created_by ?? undefined)
    const authorName = fullName(author)
    const authorEmail = author && 'email' in author ? author.email : undefined
    const authorLabel =
        authorEmail && currentUser?.email === authorEmail ? 'you' : authorName || authorEmail || 'an unknown user'
    const createdAt = humanFriendlyDetailedTime(annotation.created_at, 'MMMM DD, YYYY', 'h:mm A')
    const editable = !isSystemAnnotation && !readOnly
    const handleEdit = (): void => openModalToEditAnnotation(annotation, insightId, annotationsOverlayProps.dashboardId)
    const handleDelete = (): void => deleteAnnotation(annotation)

    if (todayRailNav) {
        return (
            <QuillAnnotationCard
                heading={heading}
                emoji={annotation.emoji}
                content={annotation.content ?? ''}
                isSystemAnnotation={isSystemAnnotation}
                author={{ name: authorName, email: authorEmail, label: authorLabel }}
                createdAt={createdAt}
                onEdit={editable ? handleEdit : undefined}
                onDelete={editable ? handleDelete : undefined}
            />
        )
    }

    return (
        <li
            className={`AnnotationCard flex flex-col w-full p-3 rounded border list-none ${
                isSystemAnnotation ? 'border-primary/30 bg-primary/5' : ''
            }`}
        >
            <div className="flex items-center gap-2">
                {annotation.emoji && <span className="text-lg leading-none shrink-0">{annotation.emoji}</span>}
                <h5 className="grow m-0 text-secondary">{heading}</h5>
                {editable && (
                    <>
                        <LemonButton
                            size="small"
                            icon={<IconPencil />}
                            tooltip="Edit this annotation"
                            onClick={handleEdit}
                            noPadding
                        />
                        <LemonButton
                            size="small"
                            icon={<IconTrash />}
                            tooltip="Delete this annotation"
                            onClick={handleDelete}
                            noPadding
                        />
                    </>
                )}
            </div>
            <div className="mt-1 flex items-center gap-3">
                {isSystemAnnotation && (
                    <LemonBadge status="primary" size="small" className="flex-shrink-0" content="PostHog" />
                )}
                <LazyTextContent text={annotation.content ?? ''} data-attr="annotation-overlay-rendered-content" />
            </div>
            {!isSystemAnnotation && (
                <div className="leading-6 mt-2 flex flex-row items-center justify-between">
                    <div>
                        <ProfilePicture
                            user={author}
                            showName
                            size="md"
                            type={annotation.creation_type === 'GIT' ? 'bot' : 'person'}
                        />{' '}
                        • {createdAt}
                    </div>
                </div>
            )}
        </li>
    )
}
