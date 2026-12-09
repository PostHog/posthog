import { useActions } from 'kea'

import { Button } from '@posthog/quill'

import { todayHighlightsLogic } from './todayHighlightsLogic'

export function TodayPulseError(): JSX.Element {
    const { retryPulse } = useActions(todayHighlightsLogic)
    return (
        <div className="TodayHome__note flex flex-wrap items-center gap-x-2">
            <span>Key numbers didn’t load.</span>
            <Button variant="outline" size="sm" onClick={retryPulse} data-attr="today-pulse-section-retry">
                Try again
            </Button>
        </div>
    )
}
