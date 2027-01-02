import { useContext, useMemo } from 'react'

import { AnnotationsOverlay, type TimeInterval } from '@posthog/quill-charts'

import { PanelHostContext } from '../panels/core/panelHostContext'
import { useAnnotationsContext } from './annotationsContext'
import { AnnotationsPopover } from './AnnotationsPopover'

const INTERVALS = new Set<string>(['second', 'minute', 'hour', 'day', 'week', 'month', 'quarter', 'year'])

export function AnnotationMarkers({ interval }: { interval?: string | null }): JSX.Element | null {
    const context = useAnnotationsContext()
    const timezone = useContext(PanelHostContext).timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone
    const settings = context?.settings
    const scope = settings?.scope
    const allAnnotations = context?.annotations
    const annotations = useMemo(
        () => (allAnnotations ?? []).filter((annotation) => !scope || scope === 'all' || annotation.scope === scope),
        [allAnnotations, scope]
    )

    if (!context || settings?.show === false) {
        return null
    }
    const { onAdd, onEdit, onDelete } = context
    return (
        <AnnotationsOverlay
            annotations={annotations}
            timezone={timezone}
            interval={interval && INTERVALS.has(interval) ? (interval as TimeInterval) : undefined}
            variant={settings?.style}
            addTargets={!!onAdd}
            popover={(popover) => (
                <AnnotationsPopover
                    key={popover.dateRange[0].getTime()}
                    popover={popover}
                    timezone={timezone}
                    onAdd={onAdd}
                    onEdit={onEdit}
                    onDelete={onDelete}
                />
            )}
        />
    )
}
