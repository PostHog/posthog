import './EditorSection.css'

import clsx from 'clsx'
import type { ReactNode } from 'react'

import { AccordionContent, AccordionItem, AccordionTrigger } from '@posthog/quill'

export function EditorSection({
    value,
    title,
    summary,
    nested = false,
    children,
}: {
    value: string
    title: string
    summary?: string
    /** A group inside another section, drawn as a lighter row. */
    nested?: boolean
    children: ReactNode
}): JSX.Element {
    return (
        <AccordionItem value={value} className={clsx('EditorSection', nested && 'EditorSection--nested')}>
            <AccordionTrigger
                className="EditorSection__trigger items-center gap-2"
                data-attr={`dashboard-v2-editor-section-${value}`}
            >
                <span className="EditorSection__title">{title}</span>
                {summary && <span className="EditorSection__summary">{summary}</span>}
            </AccordionTrigger>
            <AccordionContent className="EditorSection__content">{children}</AccordionContent>
        </AccordionItem>
    )
}
