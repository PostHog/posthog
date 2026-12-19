import { ReactNode, useState } from 'react'

import { IconCollapse, IconExpand } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillDetailLine, QuillDetailSection } from './QuillDetailSection'

interface DetailSectionProps {
    icon: ReactNode
    title: string
    /** Metadata rendered immediately after the title, before the divider (e.g. a branch tag, info icon). */
    afterTitle?: ReactNode
    /**
     * Non-interactive summary rendered at the end of the header row, after the divider (e.g. a
     * comment count). Part of the toggle when the section is collapsible — use `rightSlot` for
     * anything with its own click behavior.
     */
    meta?: ReactNode | ((open: boolean) => ReactNode)
    /** Summary below the header. A render function can adapt the summary to the section state. */
    summary?: ReactNode | ((open: boolean) => ReactNode)
    /** Interactive controls rendered outside the collapse toggle so they stay independently clickable. */
    rightSlot?: ReactNode
    line?: QuillDetailLine | null
    children: ReactNode
    /** When set, the header toggles the body open/closed. */
    collapsible?: boolean
    /** Start collapsed (only honoured when `collapsible`). */
    defaultCollapsed?: boolean
    /** Called with the new collapsed state whenever the header toggle is pressed. */
    onToggleCollapsed?: (collapsed: boolean) => void
    /** Start open on the Quill surface, where every line otherwise starts closed. Read only on mount. */
    quillDefaultOpen?: boolean
}

/**
 * Content section with an icon + title header and a spanning divider, used throughout the report
 * detail (Summary, Files changed, Reviewers, Runs, Activity). Optionally collapsible — the whole
 * header row becomes a tertiary button toggle (expand/collapse icon at the row's end), while
 * `rightSlot` stays outside it so its own controls remain clickable. Both variants render the
 * same header row, so geometry is identical regardless of expandability.
 */
export function DetailSection({
    icon,
    title,
    afterTitle,
    meta,
    summary,
    rightSlot,
    line,
    children,
    collapsible = false,
    defaultCollapsed = false,
    onToggleCollapsed,
    quillDefaultOpen = false,
}: DetailSectionProps): JSX.Element {
    const [collapsed, setCollapsed] = useState(defaultCollapsed)
    const quillSurface = useQuillSurface()
    const open = !collapsible || !collapsed
    const renderedMeta = typeof meta === 'function' ? meta(open) : meta
    const renderedSummary = typeof summary === 'function' ? summary(open) : summary

    if (quillSurface) {
        return (
            <QuillDetailSection
                title={title}
                afterTitle={afterTitle}
                line={line}
                meta={meta}
                rightSlot={rightSlot}
                defaultOpen={quillDefaultOpen}
                onToggleCollapsed={onToggleCollapsed}
            >
                {children}
            </QuillDetailSection>
        )
    }

    const toggle = (): void => {
        const next = !collapsed
        setCollapsed(next)
        onToggleCollapsed?.(next)
    }

    const headerRow = (
        <div className="flex flex-1 items-center gap-3 min-w-0">
            <div className="flex items-center gap-2 min-w-0">
                <span className="flex shrink-0 items-center text-secondary [&_svg]:size-[0.9375rem]">{icon}</span>
                <span className="truncate font-semibold text-sm text-primary tracking-tight">{title}</span>
                {afterTitle && <div className="shrink-0">{afterTitle}</div>}
            </div>
            <div className="h-px min-w-4 flex-1 bg-border-light" />
            {renderedMeta && <div className="shrink-0">{renderedMeta}</div>}
        </div>
    )

    return (
        <div className="flex flex-col gap-3">
            <div className="flex items-center gap-3 min-w-0 select-none">
                {collapsible ? (
                    // The button keeps its natural small padding so the hover state wraps the row
                    // with a little air; `-ml-2` (= the small button's 0.5rem left padding) pulls the
                    // icon back onto the content column so it aligns with static section headers and
                    // the section bodies below.
                    <LemonButton
                        type="tertiary"
                        size="small"
                        fullWidth
                        onClick={toggle}
                        aria-expanded={open}
                        sideIcon={open ? <IconCollapse /> : <IconExpand />}
                        // `-my-px` trims the small button's extra height so its baseline matches the
                        // shorter static (non-button) headers.
                        className="min-w-0 flex-1 -ml-2 -my-px"
                    >
                        {headerRow}
                    </LemonButton>
                ) : (
                    // Match the collapsible button's vertical padding so every section header sits on
                    // the same baseline whether or not it collapses.
                    <div className="flex flex-1 items-center min-w-0 py-1">{headerRow}</div>
                )}
                {rightSlot && <div className="shrink-0">{rightSlot}</div>}
            </div>
            {renderedSummary && <div className="min-w-0">{renderedSummary}</div>}
            {open && <div>{children}</div>}
        </div>
    )
}
