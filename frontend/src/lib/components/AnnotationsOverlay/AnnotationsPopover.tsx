import './AnnotationsPopover.scss'

import { useValues } from 'kea'
import posthog from 'posthog-js'
import React, { useEffect, useMemo } from 'react'

import type { AnnotationsGroupingUnit, AnnotationsPopoverContext, ChartAnnotation } from '@posthog/quill-charts'

import { Dayjs, dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { Popover } from 'lib/lemon-ui/Popover/Popover'
import { pluralize } from 'lib/utils/strings'

import { AnnotationScope, AnnotationType, DatedAnnotationType } from '~/types'

import { AnnotationCard } from './AnnotationCard'
import { annotationsOverlayLogic } from './annotationsOverlayLogic'
import { QuillAnnotationsPopover } from './QuillAnnotationsPopover'

const GROUPING_UNIT_TO_HUMAN_DAYJS_FORMAT: Record<AnnotationsGroupingUnit, string> = {
    second: 'MMMM D, YYYY H:mm:ss',
    minute: 'MMMM D, YYYY H:mm:00',
    hour: 'MMMM D, YYYY H:00',
    day: 'MMMM D, YYYY',
}

/** The chart library positions annotations by `date`. The popover reads the annotation itself. */
export interface PopoverAnnotation extends ChartAnnotation {
    annotation: DatedAnnotationType
}

interface AnnotationsPopoverProps {
    context: AnnotationsPopoverContext<PopoverAnnotation>
    /** The annotation modal opens from the popover, so a click inside it must not close the popover. */
    modalRefs: React.MutableRefObject<HTMLDivElement | null>[]
    scopeNames: Record<AnnotationScope, string>
    onAddAnnotation: (date: Dayjs) => void
    onEditAnnotation: (annotation: AnnotationType) => void
}

export function AnnotationsPopover({
    context,
    modalRefs,
    scopeNames,
    onAddAnnotation,
    onEditAnnotation,
}: AnnotationsPopoverProps): JSX.Element {
    const { anchor, annotations, dateRange, groupingUnit, locked, onClose, popoverRef, onMouseEnter, onMouseLeave } =
        context
    const { timezone, readOnly } = useValues(annotationsOverlayLogic)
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
    const handleAddAnnotation = (): void => onAddAnnotation(from)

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
                    <AnnotationCard
                        key={annotation.id}
                        annotation={annotation}
                        scopeName={scopeNames[annotation.scope]}
                        onEdit={onEditAnnotation}
                    />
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
                                <AnnotationCard
                                    key={annotation.id}
                                    annotation={annotation}
                                    scopeName={scopeNames[annotation.scope]}
                                    onEdit={onEditAnnotation}
                                />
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
