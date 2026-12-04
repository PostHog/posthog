import './EditorSection.css'

import type { ReactNode } from 'react'

import { AccordionContent, AccordionItem, AccordionTrigger } from '@posthog/quill'

export function EditorSection({
    value,
    title,
    summary,
    children,
}: {
    value: string
    title: string
    summary?: string
    children: ReactNode
}): JSX.Element {
    return (
        <AccordionItem value={value} className="EditorSection">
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
