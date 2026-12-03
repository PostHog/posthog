import clsx from 'clsx'

import { Button, Text } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import type { ComponentTitleDisplay } from './NotebookComponentShell'

/** The block's type ("SQL", "Trend") at the start of its header. In edit mode it folds the block. */
export function NotebookComponentTypeLabel({
    display,
    hasOpenComponentPanel,
    onToggleAllPanels,
}: {
    display: ComponentTitleDisplay
    hasOpenComponentPanel: boolean
    /** Only set where the panels can be toggled. */
    onToggleAllPanels?: () => void
}): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        const content = (
            <>
                {display.icon}
                <span>{display.label}</span>
            </>
        )
        return onToggleAllPanels ? (
            <Button className="shrink-0" aria-expanded={hasOpenComponentPanel} onClick={onToggleAllPanels}>
                {content}
            </Button>
        ) : (
            <Text
                size="xs"
                weight="medium"
                variant="muted"
                className="inline-flex shrink-0 items-center gap-1.5"
                render={<span />}
            >
                {content}
            </Text>
        )
    }

    const className = clsx('MarkdownNotebook__component-title', `MarkdownNotebook__component-title--${display.tone}`)
    const content = (
        <>
            {display.icon ? <span className="MarkdownNotebook__component-title-icon">{display.icon}</span> : null}
            <span>{display.label}</span>
        </>
    )
    return onToggleAllPanels ? (
        <button type="button" className={className} aria-expanded={hasOpenComponentPanel} onClick={onToggleAllPanels}>
            {content}
        </button>
    ) : (
        <div className={className}>{content}</div>
    )
}
