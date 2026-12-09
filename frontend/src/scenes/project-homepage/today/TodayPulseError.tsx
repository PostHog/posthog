import { useActions } from 'kea'

import { IconRefresh } from '@posthog/icons'
import { Button, Text } from '@posthog/quill'

import { todayHighlightsLogic } from './todayHighlightsLogic'

export function TodayPulseError(): JSX.Element {
    const { retryPulse } = useActions(todayHighlightsLogic)
    return (
        <div className="flex flex-wrap items-center gap-2">
            <Text size="sm" variant="muted" render={<p />} className="m-0">
                Couldn't load your key numbers.
            </Text>
            <Button size="sm" variant="outline" onClick={retryPulse} data-attr="today-pulse-section-retry">
                <IconRefresh />
                Retry
            </Button>
        </div>
    )
}
