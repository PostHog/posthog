import { IconSparkles } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'

export interface AiHandoffsEmptyStateProps {
    /** Tickets the AI agent is still working on. */
    inProgress: number
    hasActiveFilters: boolean
    onClearFilters: () => void
}

export function AiHandoffsEmptyState({
    inProgress,
    hasActiveFilters,
    onClearFilters,
}: AiHandoffsEmptyStateProps): JSX.Element {
    if (hasActiveFilters) {
        return (
            <div className="flex flex-col items-center gap-2 py-8 text-center">
                <span>No handoffs match these filters.</span>
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={onClearFilters}
                    data-attr="ai-handoffs-clear-filters"
                >
                    Clear filters
                </LemonButton>
            </div>
        )
    }

    return (
        <div className="flex flex-col items-center gap-1 py-10 text-center">
            <IconSparkles className="size-6 text-secondary" />
            <h3 className="mb-0 text-base font-semibold">No tickets need you right now</h3>
            <p className="mb-0 max-w-120 text-sm text-secondary">
                {inProgress > 0
                    ? `The AI agent is working on ${pluralize(inProgress, 'ticket')}. Tickets that need a teammate appear here when it finishes.`
                    : 'The AI agent is watching for new tickets. Tickets that need a teammate appear here.'}
            </p>
        </div>
    )
}
