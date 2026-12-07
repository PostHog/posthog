import { useValues } from 'kea'

import { QuillCustomerJourneysSceneActions } from './components/CustomerJourneys/QuillCustomerJourneysSceneActions'
import { FeedbackButton } from './components/FeedbackButton'
import { TaskDigestButton } from './components/TaskDigest/TaskDigestButton'
import { customerAnalyticsSceneLogic } from './customerAnalyticsSceneLogic'

// Under today-rail-nav, Configure is a row in the People pane, so the header has no Configure button.
export function QuillCustomerAnalyticsSceneActions(): JSX.Element {
    const { activeTab } = useValues(customerAnalyticsSceneLogic)

    return (
        <div className="flex flex-wrap items-center gap-2">
            <FeedbackButton id="customer-analytics-dashboard-feedback-button" />
            {activeTab === 'tasks' && <TaskDigestButton />}
            {activeTab === 'journeys' && <QuillCustomerJourneysSceneActions />}
        </div>
    )
}
