import clsx from 'clsx'

import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** The `In [n]:` / `Out[n]:` prompt beside a Jupyter cell, which folds that half of the cell. */
export function NotebookJupyterPromptButton({
    kind,
    label,
    expanded,
    disabledReason,
    dataAttr,
    onClick,
}: {
    kind: 'input' | 'output'
    label: string
    expanded: boolean
    disabledReason?: string
    dataAttr: string
    onClick: () => void
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const className = clsx(`MarkdownNotebook__jupyter-prompt-button--${kind}`, !expanded && 'line-through')
    const ariaLabel = `${expanded ? 'Hide' : 'Show'} ${kind}`
    const tooltip = expanded ? 'click to hide' : 'click to show'

    if (quillSurface) {
        return (
            <Button
                variant="link-foreground"
                size="inline"
                className={clsx('font-mono', className)}
                aria-label={ariaLabel}
                aria-expanded={expanded}
                data-attr={dataAttr}
                tooltip={tooltip}
                disabledReason={disabledReason}
                onClick={onClick}
            >
                {label}
            </Button>
        )
    }

    return (
        <LemonButton
            size="xxsmall"
            noPadding
            className={className}
            aria-label={ariaLabel}
            aria-expanded={expanded}
            data-attr={dataAttr}
            tooltip={tooltip}
            disabledReason={disabledReason}
            onClick={onClick}
        >
            {label}
        </LemonButton>
    )
}
