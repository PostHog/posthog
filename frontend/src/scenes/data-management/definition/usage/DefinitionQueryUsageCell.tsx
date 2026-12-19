import { IconWarning } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'

import { Sparkline } from 'lib/components/Sparkline'
import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import type { QueryUsageApi } from 'products/event_definitions/frontend/generated/api.schemas'

export function DefinitionQueryUsageCell({
    usage,
    loading,
}: {
    usage: QueryUsageApi | null | undefined
    loading: boolean
}): JSX.Element {
    if (loading) {
        return <LemonSkeleton className="h-4 w-16 ml-auto" />
    }
    if (!usage) {
        return (
            <Tooltip title="Couldn't load query counts. Refresh the page to try again.">
                <span className="inline-flex items-center gap-1 text-secondary">
                    <IconWarning className="text-warning" />
                    Couldn't load
                </span>
            </Tooltip>
        )
    }
    return (
        <div className="flex items-center justify-end gap-2">
            {usage.total > 0 && (
                <Sparkline
                    className="h-6 w-20"
                    type="bar"
                    name="Queries"
                    data={usage.daily.map((day) => day.count)}
                    labels={usage.daily.map((day) => day.date)}
                />
            )}
            <span className="tabular-nums">{humanFriendlyNumber(usage.total)}</span>
        </div>
    )
}
