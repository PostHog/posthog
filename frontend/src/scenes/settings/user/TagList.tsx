import { ReactNode } from 'react'

import { LemonTag, Tooltip } from '@posthog/lemon-ui'

type TagListProps = {
    onMoreClick?: () => void
    tags: string[]
    /** Content of the "+N more" tooltip. Defaults to the hidden tags, comma separated. */
    tooltip?: ReactNode
}

export function TagList({ tags, onMoreClick, tooltip }: TagListProps): JSX.Element {
    return (
        <span className="flex flex-wrap gap-1">
            {tags.slice(0, 4).map((x) => (
                <LemonTag key={x}>{x}</LemonTag>
            ))}
            {tags.length > 4 && (
                <Tooltip title={tooltip ?? tags.slice(4).join(', ')}>
                    <LemonTag tabIndex={0} onClick={onMoreClick} forceClickable={!!onMoreClick}>
                        +{tags.length - 4} more
                    </LemonTag>
                </Tooltip>
            )}
        </span>
    )
}
