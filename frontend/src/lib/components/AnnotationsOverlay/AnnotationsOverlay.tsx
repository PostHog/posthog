import { BindLogic, useActions, useValues } from 'kea'
import React, { Suspense, useEffect, useMemo, useRef } from 'react'

import { AnnotationsOverlay as ChartAnnotationsOverlay } from '@posthog/quill-charts'

import { useKeepMountedWhileOpen } from 'lib/hooks/useKeepMountedWhileOpen'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { insightLogic } from 'scenes/insights/insightLogic'

import type { TrendsFilter } from '~/queries/schema/schema-general'

import { annotationModalLogic, annotationScopeToName } from 'products/annotations/frontend/logics/annotationModalLogic'

import { AnnotationsOverlayLogicProps, annotationsOverlayLogic } from './annotationsOverlayLogic'
import { AnnotationsPopover, type PopoverAnnotation } from './AnnotationsPopover'

// The modal carries a markdown editor, which a chart needs only once someone adds or edits an annotation.
const AnnotationModal = lazyWithRetry(() =>
    import('products/annotations/frontend/components/AnnotationModal').then((m) => ({ default: m.AnnotationModal }))
)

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

/** The chart library's annotations overlay, fed with this insight's annotations and the app's popover and modal. */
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
    const { relevantAnnotations, timezone, intervalUnit, readOnly, insightId } = useValues(logic)
    const { openModalToCreateAnnotation, openModalToEditAnnotation, closeModal } = useActions(annotationModalLogic)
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

    const chartAnnotations = useMemo<PopoverAnnotation[]>(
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
                    <AnnotationsPopover
                        context={context}
                        modalRefs={[modalContentRef, modalOverlayRef]}
                        scopeNames={annotationScopeToName}
                        onAddAnnotation={(date) =>
                            openModalToCreateAnnotation(date, insightId, insightProps.dashboardId)
                        }
                        onEditAnnotation={(annotation) =>
                            openModalToEditAnnotation(annotation, insightId, insightProps.dashboardId)
                        }
                    />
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
