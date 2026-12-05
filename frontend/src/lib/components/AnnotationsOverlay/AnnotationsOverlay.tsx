import './AnnotationsOverlay.scss'

import { BindLogic, useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import React, { Suspense, useEffect, useMemo, useRef } from 'react'

import { IconPencil, IconTrash } from '@posthog/icons'
import { AnnotationsOverlay as ChartAnnotationsOverlay } from '@posthog/quill-charts'
import type { AnnotationsGroupingUnit, AnnotationsPopoverContext, ChartAnnotation } from '@posthog/quill-charts'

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
import { AnnotationType, DatedAnnotationType } from '~/types'

import { annotationModalLogic, annotationScopeToName } from 'products/annotations/frontend/logics/annotationModalLogic'

import { AnnotationsOverlayLogicProps, annotationsOverlayLogic } from './annotationsOverlayLogic'
import { QuillAnnotationCard } from './QuillAnnotationCard'
import { QuillAnnotationsPopover } from './QuillAnnotationsPopover'

// The modal carries a markdown editor, which a chart needs only once someone adds or edits an annotation.
const AnnotationModal = lazyWithRetry(() =>
    import('products/annotations/frontend/components/AnnotationModal').then((m) => ({ default: m.AnnotationModal }))
)

const GROUPING_UNIT_TO_HUMAN_DAYJS_FORMAT: Record<AnnotationsGroupingUnit, string> = {
    second: 'MMMM D, YYYY H:mm:ss',
    minute: 'MMMM D, YYYY H:mm:00',
    hour: 'MMMM D, YYYY H:00',
    day: 'MMMM D, YYYY',
}

/** The chart library positions annotations by `date`. The popover reads the annotation itself. */
interface OverlayAnnotation extends ChartAnnotation {
    annotation: DatedAnnotationType
}

export interface AnnotationsOverlayProps {
    insightNumericId: AnnotationsOverlayLogicProps['insightNumericId']
    dates: string[]
    /** Series whose bar anchors the badges in a grouped bar layout. */
    seriesKey?: string
    /** Forwarded to the kea logic key so multiple overlays on the same insight don't
     *  collide. Used by compare-against-previous bar charts to show one overlay per period. */
    kind?: string
    annotationsScope?: AnnotationsOverlayLogicProps['annotationsScope']
    annotationsStyle?: TrendsFilter['annotationsStyle']
}

export const AnnotationsOverlay = React.memo(function AnnotationsOverlay({
    dates,
    insightNumericId,
    seriesKey,
    kind,
    annotationsScope,
    annotationsStyle,
}: AnnotationsOverlayProps): JSX.Element {
    const { insightProps } = useValues(insightLogic)

    const annotationsOverlayLogicProps: AnnotationsOverlayLogicProps = {
        ...insightProps,
        dashboardId: insightProps.dashboardId,
        insightNumericId,
        dates,
        kind,
        annotationsScope,
    }
    const logic = annotationsOverlayLogic(annotationsOverlayLogicProps)
    const { relevantAnnotations, timezone, intervalUnit, readOnly } = useValues(logic)
    const { closeModal } = useActions(annotationModalLogic)
    const { isModalOpen } = useValues(annotationModalLogic)
    // Grace-extended so the modal's exit animation finishes before its lazy subtree unmounts.
    const shouldRenderAnnotationModal = useKeepMountedWhileOpen(isModalOpen)

    useEffect(() => {
        return () => {
            closeModal()
        }
    }, [closeModal])

    const modalContentRef = useRef<HTMLDivElement | null>(null)
    const modalOverlayRef = useRef<HTMLDivElement | null>(null)

    const chartAnnotations = useMemo<OverlayAnnotation[]>(
        () =>
            relevantAnnotations.map((annotation) => ({
                id: annotation.id,
                date: annotation.date_marker.toISOString(),
                emoji: annotation.emoji,
                annotation,
            })),
        [relevantAnnotations]
    )

    return (
        <BindLogic logic={annotationsOverlayLogic} props={annotationsOverlayLogicProps}>
            <ChartAnnotationsOverlay
                annotations={chartAnnotations}
                dates={dates}
                timezone={timezone}
                interval={intervalUnit}
                seriesKey={seriesKey}
                variant={annotationsStyle}
                // Tick badges are only targets for adding an annotation.
                addTargets={!readOnly}
                popover={(context) => (
                    <AnnotationsPopover context={context} modalRefs={[modalContentRef, modalOverlayRef]} />
                )}
            />
            {shouldRenderAnnotationModal ? (
                <Suspense fallback={null}>
                    <AnnotationModal
                        contentRef={(el) => (modalContentRef.current = el)}
                        overlayRef={(el) => (modalOverlayRef.current = el)}
                    />
                </Suspense>
            ) : null}
        </BindLogic>
    )
})

function AnnotationsPopover({
    context,
    modalRefs,
}: {
    context: AnnotationsPopoverContext<OverlayAnnotation>
    /** The annotation modal opens from the popover, so a click inside it must not close the popover. */
    modalRefs: React.MutableRefObject<HTMLDivElement | null>[]
}): JSX.Element {
    const { anchor, annotations, dateRange, groupingUnit, locked, onClose, popoverRef, onMouseEnter, onMouseLeave } =
        context
    const { insightId, timezone, annotationsOverlayProps, readOnly } = useValues(annotationsOverlayLogic)
    const { openModalToCreateAnnotation } = useActions(annotationModalLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const overlayRefs = [context.overlayRef, ...modalRefs]

    const popoverAnnotations = useMemo(() => annotations.map(({ annotation }) => annotation), [annotations])

    // Capture event when popup is shown with a system annotation
    useEffect(() => {
        if (popoverAnnotations.some((annotation: AnnotationType) => annotation.id === -1 || annotation.id === -2)) {
            posthog.capture('person_property_incident_annotation_viewed', {
                annotation_count: popoverAnnotations.length,
                has_system_annotation: true,
            })
        }
    }, [popoverAnnotations])

    const from = dayjs(dateRange[0]).tz(timezone)
    const to = dayjs(dateRange[1]).tz(timezone)
    const format = GROUPING_UNIT_TO_HUMAN_DAYJS_FORMAT[groupingUnit]
    const titleDate =
        from.valueOf() === to.valueOf() ? from.format(format) : `${from.format(format)} – ${to.format(format)}`
    const title = `${pluralize(popoverAnnotations.length, 'annotation')} • ${titleDate}`
    const handleAddAnnotation = (): void =>
        openModalToCreateAnnotation(from, insightId, annotationsOverlayProps.dashboardId)

    if (todayRailNav) {
        return (
            <QuillAnnotationsPopover
                open
                anchor={anchor}
                popupRef={popoverRef}
                insideRefs={overlayRefs}
                title={title}
                locked={locked}
                annotationCount={popoverAnnotations.length}
                onClose={onClose}
                onMouseEnter={onMouseEnter}
                onMouseLeave={onMouseLeave}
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
            referenceElement={anchor}
            floatingRef={popoverRef}
            visible
            onClickOutside={onClose}
            onMouseEnterInside={onMouseEnter}
            onMouseLeaveInside={onMouseLeave}
            showArrow
            padded={false}
            overflowHidden
            overlay={
                <LemonModal
                    inline
                    title={title}
                    footer={
                        readOnly ? undefined : (
                            <LemonButton type="primary" onClick={handleAddAnnotation} disabled={!locked}>
                                Add annotation
                            </LemonButton>
                        )
                    }
                    closable={locked}
                    onClose={onClose}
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
