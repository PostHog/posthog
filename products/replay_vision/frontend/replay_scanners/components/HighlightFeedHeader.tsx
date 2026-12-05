import clsx from 'clsx'
import { useActions, useValues } from 'kea'

import { IconChevronDown } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { FEED_DATE_OPTIONS, feedWindowOption, highlightFeedLogic } from '../highlightFeedLogic'
import { HighlightFeedCustomizeButton } from './HighlightFeedCustomizeButton'

export function HighlightFeedHeader({ className }: { className?: string }): JSX.Element {
    const { dateFrom } = useValues(highlightFeedLogic)
    const { setDateFrom } = useActions(highlightFeedLogic)
    return (
        <div className={clsx('flex flex-wrap items-center gap-x-4 gap-y-2', className)}>
            <h3 className="m-0 text-base font-semibold">Sessions worth watching</h3>
            <div className="ml-auto flex items-center gap-1">
                <LemonMenu
                    items={FEED_DATE_OPTIONS.map((option) => ({
                        label: option.label,
                        active: option.value === dateFrom,
                        onClick: () => setDateFrom(option.value),
                    }))}
                >
                    <LemonButton
                        size="small"
                        type="tertiary"
                        sideIcon={<IconChevronDown />}
                        data-attr="vision-highlight-feed-range"
                    >
                        {feedWindowOption(dateFrom)?.label ?? dateFrom}
                    </LemonButton>
                </LemonMenu>
                <HighlightFeedCustomizeButton />
            </div>
        </div>
    )
}
