import type { ReactNode } from 'react'

import { cn } from '@posthog/quill'

import type { SceneHeaderFit } from './useSceneHeaderFit'

export interface QuillSceneHeaderProps {
    back?: ReactNode
    icon?: ReactNode
    title: ReactNode
    actions?: ReactNode
    /** The title holds no text that can truncate, so the row shrinks the trail in `back` before it narrows the title. */
    rigidTitle?: boolean
    className?: string
    /** Keeps one line in a narrow scene. The consistent scene header folds its menus and actions instead of wrapping. */
    noWrap?: boolean
    titleClassName?: string
    /**
     * Adds a second line under the title and actions. The sidebar pane header sets it without a `summary`
     * when the scene header beside it has a second line, so both bottom borders stay in one line.
     */
    twoLines?: boolean
    summary?: ReactNode
    /** How far the first row has folded. Its parts read the `data-fold-*` attributes this sets. */
    fit?: SceneHeaderFit | null
}

/**
 * The title bar under the Today layout, for both a scene and the sidebar pane beside it. One component with a fixed
 * height keeps the two bottom borders in one line across the window.
 */
export function QuillSceneHeader({
    back,
    icon,
    title,
    actions,
    rigidTitle,
    className,
    noWrap,
    titleClassName,
    twoLines,
    summary,
    fit,
}: QuillSceneHeaderProps): JSX.Element {
    const foldAttributes = {
        'data-fold-crumbs': fit?.crumbsCompact || undefined,
        'data-fold-menus': fit?.menusFolded || undefined,
        'data-fold-actions': fit?.actionsFolded || undefined,
    }
    const row = (
        <>
            {back}
            {icon && (
                <span className="flex size-4 shrink-0 items-center justify-center text-sm [&_svg]:size-4" aria-hidden>
                    {icon}
                </span>
            )}
            <div
                className={cn(
                    'flex flex-1 items-center gap-1',
                    rigidTitle ? 'min-w-min' : 'min-w-0',
                    !rigidTitle && !noWrap && '@max-xl/main-content:min-w-48',
                    titleClassName
                )}
            >
                {title}
            </div>
            {actions && (
                <div
                    className={cn(
                        'ml-auto flex shrink-0 items-center gap-1',
                        !noWrap &&
                            '@max-xl/main-content:shrink @max-xl/main-content:flex-wrap @max-xl/main-content:justify-end'
                    )}
                >
                    {actions}
                </div>
            )}
        </>
    )

    if (twoLines) {
        // The first line sits where a one-line header centers its 28px buttons, 7px down, so a one-line header beside
        // this one keeps its buttons on the same line.
        return (
            <header
                data-quill
                {...foldAttributes}
                className={cn(
                    'flex shrink-0 flex-col gap-0.5 border-b border-[var(--border)] px-4 pt-1.75 pb-1.5',
                    className
                )}
            >
                <div className="flex h-7 min-w-0 items-center gap-1">{row}</div>
                {/* 24px, so the descriptor's editor opens in the line without moving the row below. */}
                <div className="flex h-6 min-w-0 items-center">{summary}</div>
            </header>
        )
    }

    return (
        <header
            data-quill
            {...foldAttributes}
            className={cn(
                'flex h-10.5 shrink-0 items-center gap-1 border-b border-[var(--border)] px-4',
                !noWrap &&
                    '@max-xl/main-content:h-auto @max-xl/main-content:min-h-10.5 @max-xl/main-content:flex-wrap @max-xl/main-content:gap-y-2 @max-xl/main-content:py-2',
                className
            )}
        >
            {row}
        </header>
    )
}
