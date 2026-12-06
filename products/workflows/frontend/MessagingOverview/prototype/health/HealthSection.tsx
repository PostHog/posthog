// PROTOTYPE (throwaway): the Health tab. The fix list from #106508 comes first, then the warm-up and the domain
// check, then the provider and workflow breakdowns. Today's full Reputation page stays one click away below.
import { LemonCollapse } from '@posthog/lemon-ui'

import { WorkflowsReputation } from '../../../Workflows/Reputation/WorkflowsReputation'
import { DomainCheckCard } from './DomainCheckCard'
import { WarmUpCard } from './WarmUpCard'
import { WorkflowsReputationActions } from './WorkflowsReputationActions'

export function HealthSection(): JSX.Element {
    return (
        <div className="flex flex-col gap-6" data-attr="prototype-health">
            <WorkflowsReputationActions
                middle={
                    <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-2">
                        <WarmUpCard />
                        <DomainCheckCard />
                    </div>
                }
            />
            <LemonCollapse
                panels={[
                    {
                        key: 'full',
                        header: "Full reputation report (today's Reputation page)",
                        content: <WorkflowsReputation />,
                    },
                ]}
            />
        </div>
    )
}
