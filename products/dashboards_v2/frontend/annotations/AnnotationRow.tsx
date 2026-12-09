import './AnnotationRow.css'

import clsx from 'clsx'
import { useLayoutEffect, useRef, useState } from 'react'

import { IconPencil, IconTrash } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'

import type { ChartAnnotation } from './annotationSettings'

const SCOPE_TAGS = { project: 'Project', organization: 'Organization' } as const

export function AnnotationRow({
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
