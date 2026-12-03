import clsx from 'clsx'
import { ReactNode } from 'react'

import { Text } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

type NotebookCellMessageVariant = 'muted' | 'code' | 'error' | 'note'

const LEMON_CLASS: Record<NotebookCellMessageVariant, string> = {
    muted: 'text-xs text-muted',
    code: 'text-xs text-muted font-mono',
    error: 'text-xs font-mono text-danger whitespace-pre-wrap',
    note: 'text-secondary',
}

/** A node's one-line status, placeholder or error text. `className` carries the layout both branches share. */
export function NotebookCellMessage({
    variant = 'muted',
    className,
    children,
}: {
    variant?: NotebookCellMessageVariant
    className?: string
    children: ReactNode
}): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <div data-quill className={className}>
                <Text
                    size="xs"
                    variant={variant === 'error' ? 'destructive' : 'muted'}
                    className={clsx(
                        'm-0',
                        (variant === 'code' || variant === 'error') && 'font-mono',
                        variant === 'error' && 'whitespace-pre-wrap'
                    )}
                >
                    {children}
                </Text>
            </div>
        )
    }

    return <div className={clsx(className, LEMON_CLASS[variant])}>{children}</div>
}
