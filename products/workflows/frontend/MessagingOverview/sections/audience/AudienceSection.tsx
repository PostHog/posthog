import { useActions, useValues } from 'kea'

import { LemonTabs } from '@posthog/lemon-ui'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { OptOutScene } from '../../../OptOuts/OptOutScene'
import { SuppressionScene } from '../../../Suppression/SuppressionScene'
import { AudienceSub } from '../../hubUrl'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'
import { EngagementTab } from './EngagementTab'
import { RecipientsTab } from './RecipientsTab'

export function AudienceSection({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { hub } = useValues(messagingOverviewLogic)
    const { setSection } = useActions(messagingOverviewLogic)
    const sub: AudienceSub = hub.sub ?? 'recipients'

    return (
        <section className="flex min-w-0 flex-col" data-attr="messaging-hub-audience">
            <LemonTabs<AudienceSub>
                size="small"
                activeKey={sub}
                onChange={(next) => setSection('audience', next)}
                data-attr="messaging-hub-audience-tabs"
                tabs={[
                    { key: 'recipients', label: 'Recipients', content: <RecipientsTab /> },
                    { key: 'engagement', label: 'Engagement', content: <EngagementTab overview={overview} /> },
                    { key: 'topics', label: 'Topics', content: <OptOutScene /> },
                    { key: 'suppression', label: 'Suppression list', content: <SuppressionScene /> },
                ]}
            />
        </section>
    )
}
