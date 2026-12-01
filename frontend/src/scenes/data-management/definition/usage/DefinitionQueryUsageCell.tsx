import { Tooltip } from '@posthog/lemon-ui'

import { Sparkline } from 'lib/components/Sparkline'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import type { QueryUsageApi } from 'products/event_definitions/frontend/generated/api.schemas'

export function DefinitionQueryUsageCell({ usage }: { usage: QueryUsageApi | null | undefined }): JSX.Element {
    if (!usage) {
        return (
            <Tooltip title="Couldn't load query counts. Refresh the page to try again.">
                <span className="text-secondary">-</span>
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
