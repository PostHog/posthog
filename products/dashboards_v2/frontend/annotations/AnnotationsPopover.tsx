import './AnnotationsPopover.css'

import { useState } from 'react'

import { Button } from '@posthog/quill'
import type { AnnotationsPopoverContext } from '@posthog/quill-charts'

import { QuillAnnotationsPopover } from 'lib/components/AnnotationsOverlay/QuillAnnotationsPopover'
import { dayjs } from 'lib/dayjs'
import { pluralize } from 'lib/utils/strings'

import { AnnotationRow } from './AnnotationRow'
import type { AnnotationActions } from './annotationsContext'
import type { ChartAnnotation } from './annotationSettings'

const COLLAPSED_COUNT = 4

export function AnnotationsPopover({
    popover,
    timezone,
    onAdd,
    onEdit,
    onDelete,
}: AnnotationActions & {
    popover: AnnotationsPopoverContext<ChartAnnotation>
    timezone: string
}): JSX.Element {
    const [expanded, setExpanded] = useState(false)
    const inZone = (value: string | number | Date): dayjs.Dayjs => dayjs(value).tz(timezone)

    // Newest first, so a busy date opens on what just happened.
    const annotations = [...popover.annotations].sort((a, b) => b.date.localeCompare(a.date))
    const shownAnnotations = expanded ? annotations : annotations.slice(0, COLLAPSED_COUNT)
    const [fromDay, toDay] = popover.dateRange.map(inZone)
    const thisYear = fromDay.year() === dayjs().year() && toDay.year() === dayjs().year()
    const format = popover.groupingUnit !== 'day' ? 'MMM D, h:mm A' : thisYear ? 'MMM D' : 'MMM D, YYYY'
    const from = fromDay.format(format)
    const to = toDay.format(format)

    return (
        <QuillAnnotationsPopover
            open
            anchor={popover.anchor}
            popupRef={popover.popoverRef}
            insideRefs={[popover.overlayRef]}
            title={`${pluralize(annotations.length, 'annotation')} · ${from === to ? from : `${from} – ${to}`}`}
            widthClassName="w-[26rem]"
            locked={popover.locked}
            annotationCount={annotations.length}
            onClose={popover.onClose}
            onMouseEnter={popover.onMouseEnter}
            onMouseLeave={popover.onMouseLeave}
            onAddAnnotation={onAdd ? () => onAdd(popover.dateRange[0].toISOString()) : undefined}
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
                                    onEdit={editable && onEdit ? () => onEdit(annotation) : undefined}
                                    onDelete={editable && onDelete ? () => onDelete(annotation) : undefined}
                                />
                            )
                        })}
                    </div>
                ))}
                {shownAnnotations.length < annotations.length && (
                    <Button
                        variant="link"
                        size="sm"
                        className="self-start"
                        data-attr="dashboard-v2-annotations-show-all"
                        onClick={() => setExpanded(true)}
                    >
                        Show all {annotations.length}
                    </Button>
                )}
            </div>
        </QuillAnnotationsPopover>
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
