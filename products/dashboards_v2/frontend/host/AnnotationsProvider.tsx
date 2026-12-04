import { useActions, useValues } from 'kea'
import { type ReactNode, Suspense, lazy, useEffect, useMemo, useRef } from 'react'

import { isSystemAnnotation } from 'lib/components/AnnotationsOverlay/AnnotationsOverlay'
import { dayjs } from 'lib/dayjs'
import { humanFriendlyDetailedTime } from 'lib/utils/datetime'
import { fullName } from 'lib/utils/strings'
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { annotationsModel } from '~/models/annotationsModel'
import { AnnotationScope, type AnnotationType } from '~/types'

import { annotationModalLogic } from 'products/annotations/frontend/logics/annotationModalLogic'

import { type AnnotationActions, AnnotationsContext, type ChartAnnotations } from '../annotations/annotationsContext'
import type { ChartAnnotation } from '../annotations/annotationSettings'

// The modal pulls in the markdown editor, so it loads only once someone opens it.
const QuillAnnotationModal = lazy(async () => ({
    default: (await import('products/annotations/frontend/components/QuillAnnotationModal')).QuillAnnotationModal,
}))

// Insight and dashboard annotations belong to v1 objects a board doesn't show.
const SHOWN_SCOPES: Partial<Record<string, ChartAnnotation['scope']>> = {
    [AnnotationScope.Project]: 'project',
    [AnnotationScope.Organization]: 'organization',
}

/**
 * Gives the time-series charts inside the annotations in `SHOWN_SCOPES`, with add, edit and delete through
 * the annotation modal. PostHog wiring for a host, like `createQueryBatchRunner`; no primitive imports it.
 */
export function AnnotationsProvider({ timezone, children }: { timezone: string; children: ReactNode }): JSX.Element {
    const { annotations: saved, next, annotationsLoading } = useValues(annotationsModel)
    const { deleteAnnotation, loadAnnotationsNext } = useActions(annotationsModel)
    const { openModalToCreateAnnotation, openModalToEditAnnotation } = useActions(annotationModalLogic)
    const { isModalOpen } = useValues(annotationModalLogic)
    const { currentTeamId } = useValues(teamLogic)
    const modalOpened = useRef(false)
    modalOpened.current ||= isModalOpen
    // The model loads one page; older markers are on the next ones.
    useEffect(() => {
        if (next && !annotationsLoading) {
            loadAnnotationsNext()
        }
    }, [next, annotationsLoading, loadAnnotationsNext])
    const { user: currentUser } = useValues(userLogic)
    const byId = useMemo(() => new Map(saved.map((annotation) => [annotation.id, annotation])), [saved])
    const annotations = useMemo(
        (): ChartAnnotation[] =>
            saved.flatMap((annotation) => {
                const scope = SHOWN_SCOPES[annotation.scope]
                if (!annotation.date_marker || !scope) {
                    return []
                }
                const system = isSystemAnnotation(annotation)
                const author =
                    annotation.creation_type === 'GIT'
                        ? { first_name: 'GitHub automation' }
                        : (annotation.created_by ?? undefined)
                const name = fullName(author)
                const email = author && 'email' in author ? author.email : undefined
                return [
                    {
                        id: annotation.id,
                        date: annotation.date_marker.toISOString(),
                        content: annotation.content ?? '',
                        scope,
                        emoji: annotation.emoji,
                        system,
                        author: {
                            name,
                            email,
                            label: email && currentUser?.email === email ? 'you' : name || email || 'an unknown user',
                        },
                        createdAt: humanFriendlyDetailedTime(annotation.created_at, 'MMMM DD, YYYY', 'h:mm A'),
                        editable: !system,
                    },
                ]
            }),
        [saved, currentUser?.email]
    )
    const annotationActions = useMemo((): AnnotationActions => {
        const withSaved =
            (act: (annotation: AnnotationType) => void) =>
            ({ id }: ChartAnnotation): void => {
                const annotation = byId.get(Number(id))
                if (annotation) {
                    act(annotation)
                }
            }
        return {
            onAdd: (date) => openModalToCreateAnnotation(dayjs(date).tz(timezone)),
            onEdit: withSaved((annotation) => openModalToEditAnnotation(annotation)),
            onDelete: withSaved(deleteAnnotation),
        }
    }, [byId, timezone, openModalToCreateAnnotation, openModalToEditAnnotation, deleteAnnotation])
    const value = useMemo(
        (): ChartAnnotations => ({
            ...annotationActions,
            annotations,
            settings: {},
            projectId: currentTeamId ?? undefined,
        }),
        [annotationActions, annotations, currentTeamId]
    )
    return (
        <AnnotationsContext.Provider value={value}>
            {children}
            {modalOpened.current && (
                <Suspense fallback={null}>
                    <QuillAnnotationModal />
                </Suspense>
            )}
        </AnnotationsContext.Provider>
    )
}
