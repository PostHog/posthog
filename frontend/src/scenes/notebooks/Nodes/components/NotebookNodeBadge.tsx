import { ReactNode } from 'react'

import { LemonTag, LemonTagProps, LemonTagType } from '@posthog/lemon-ui'
import { Badge } from '@posthog/quill'

import { quillBadgeVariant } from 'lib/lemon-ui/LemonTag/quillBadgeVariant'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** A small status label in a node's summary. */
export function NotebookNodeBadge({
    type,
    size,
    className,
    children,
}: {
    type?: LemonTagType
    /** Lemon only: quill badges have one size. */
    size?: LemonTagProps['size']
    className?: string
    children: ReactNode
}): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <Badge variant={quillBadgeVariant(type)} className={className}>
                {children}
            </Badge>
        )
    }

    return (
        <LemonTag type={type} size={size} className={className}>
            {children}
        </LemonTag>
    )
}
