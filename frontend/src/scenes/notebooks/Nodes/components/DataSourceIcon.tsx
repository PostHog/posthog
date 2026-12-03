import { IconDatabase, IconPiggyBank } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'
import { Tooltip as QuillTooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

type DataSource = 'revenue-analytics' | 'properties'

const SOURCE_LABELS: Record<DataSource, string> = {
    'revenue-analytics': 'From Revenue analytics',
    properties: 'From group properties',
}

export function DataSourceIcon({ source }: { source: DataSource | null }): JSX.Element | null {
    const quillSurface = useQuillSurface()

    if (!source) {
        return null
    }

    const label = SOURCE_LABELS[source]

    if (quillSurface) {
        const Icon = source === 'revenue-analytics' ? IconPiggyBank : IconDatabase
        return (
            <QuillTooltip>
                <TooltipTrigger
                    delay={0}
                    render={<span data-quill tabIndex={0} aria-label={label} className="inline-flex" />}
                >
                    <Icon
                        className="size-3 text-muted-foreground"
                        data-attr={source === 'revenue-analytics' ? 'piggybank-icon' : 'database-icon'}
                    />
                </TooltipTrigger>
                <TooltipContent>{label}</TooltipContent>
            </QuillTooltip>
        )
    }

    if (source === 'revenue-analytics') {
        return (
            <Tooltip title={label}>
                <IconPiggyBank className="w-3 h-3 text-muted" data-attr="piggybank-icon" />
            </Tooltip>
        )
    }

    return (
        <Tooltip title={label}>
            <IconDatabase className="w-3 h-3 text-muted" data-attr="database-icon" />
        </Tooltip>
    )
}
