import { MouseEvent } from 'react'

import { LemonTag } from '@posthog/lemon-ui'
import { Badge, Spinner as QuillSpinner } from '@posthog/quill'

import { quillBadgeVariant } from 'lib/lemon-ui/LemonTag/quillBadgeVariant'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import type { NotebookComponentToolbarTitleStatus } from './componentToolbarExtras'

function getStatusClickHandler(
    status: NotebookComponentToolbarTitleStatus
): ((event: MouseEvent<HTMLElement>) => void) | undefined {
    if (status.loading || !status.onClick) {
        return undefined
    }
    return (event) => {
        event.stopPropagation()
        status.onClick?.()
    }
}

export function NotebookComponentTitleStatus({ status }: { status: NotebookComponentToolbarTitleStatus }): JSX.Element {
    const quillSurface = useQuillSurface()
    const onClick = getStatusClickHandler(status)

    if (quillSurface) {
        return (
            <Badge
                variant={quillBadgeVariant(status.type)}
                className="shrink-0 uppercase"
                title={status.tooltip}
                aria-busy={status.loading || undefined}
                render={onClick ? <button type="button" onClick={onClick} /> : undefined}
            >
                {status.loading ? <QuillSpinner /> : null}
                <span>{status.label}</span>
            </Badge>
        )
    }

    return (
        <LemonTag
            type={status.type}
            size="small"
            className="uppercase shrink-0"
            icon={status.loading ? <Spinner textColored /> : undefined}
            disabledReason={status.loading ? 'Updating status' : undefined}
            title={status.tooltip}
            onClick={onClick}
        >
            {status.label}
        </LemonTag>
    )
}
