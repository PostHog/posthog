import { useActions, useMountedLogic } from 'kea'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { messagingOverviewLogic } from '../messagingOverviewLogic'
import { AlertsRail } from './AlertsRail'
import { HealthCard } from './HealthCard'
import { HeroChart } from './HeroChart'
import { overviewCardsLogic } from './overviewCardsLogic'
import { PostClickReplaysCard } from './PostClickReplaysCard'
import { UpcomingCard } from './UpcomingCard'

export function OverviewSection({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    useMountedLogic(overviewCardsLogic)
    const { setSection } = useActions(messagingOverviewLogic)

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-hub-overview">
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
                <HeroChart overview={overview} />
                <HealthCard overview={overview} onInspect={() => setSection('health')} />
            </div>
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-3">
                <AlertsRail overview={overview} />
                <PostClickReplaysCard />
                <UpcomingCard onOpenCalendar={() => setSection('calendar')} />
            </div>
        </div>
    )
}
