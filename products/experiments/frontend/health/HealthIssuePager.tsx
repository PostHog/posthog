import { IconChevronLeft, IconChevronRight } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

export function HealthIssuePager({
    index,
    total,
    onPrevious,
    onNext,
}: {
    /** Zero-based position of the shown issue among the issues. */
    index: number
    total: number
    onPrevious: () => void
    onNext: () => void
}): JSX.Element {
    return (
        <div className="flex shrink-0 items-center gap-1" data-attr="experiment-health-issue-pager">
            <LemonButton
                size="xsmall"
                icon={<IconChevronLeft />}
                tooltip="Previous issue"
                disabledReason={index === 0 ? 'This is the first issue' : undefined}
                onClick={onPrevious}
                data-attr="experiment-health-previous-issue"
            />
            <span className="text-sm text-secondary whitespace-nowrap">
                <span translate="no">{index + 1}</span>
                <span> of </span>
                <span translate="no">{total}</span>
            </span>
            <LemonButton
                size="xsmall"
                icon={<IconChevronRight />}
                tooltip="Next issue"
                disabledReason={index === total - 1 ? 'This is the last issue' : undefined}
                onClick={onNext}
                data-attr="experiment-health-next-issue"
            />
        </div>
    )
}
