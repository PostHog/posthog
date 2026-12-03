import { BindLogic } from 'kea'

import { AfterClickingCard } from './AfterClickingCard'
import { ConversionEventBar } from './ConversionEventBar'
import { emailImpactLogic } from './emailImpactLogic'
import { ImpactFunnelCard } from './ImpactFunnelCard'
import type { SensitiveSends } from './impactSteps'

export function EmailImpactTab({
    workflowId,
    sensitive = 'none',
}: {
    workflowId: string
    sensitive?: SensitiveSends
}): JSX.Element {
    return (
        <BindLogic logic={emailImpactLogic} props={{ workflowId, sensitive }}>
            <div className="flex flex-col gap-4" data-attr="email-impact-tab">
                <ConversionEventBar />
                <ImpactFunnelCard />
                <AfterClickingCard />
            </div>
        </BindLogic>
    )
}
