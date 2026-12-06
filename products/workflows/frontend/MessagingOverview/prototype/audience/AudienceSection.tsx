// PROTOTYPE (throwaway): the Audience tab. Recipients and Engagement are new; Topics and the suppression list are
// the real opt-out and suppression pages, moved here from Settings.
import { LemonTabs } from 'lib/lemon-ui/LemonTabs'

import { OptOutScene } from '../../../OptOuts/OptOutScene'
import { SuppressionScene } from '../../../Suppression/SuppressionScene'
import { setPrototypeParams, usePrototypeParams } from '../prototypeParams'
import { EngagementTab } from './EngagementTab'
import { RecipientsTab } from './RecipientsTab'

const SUB_TABS = ['recipients', 'engagement', 'topics', 'suppression'] as const
type AudienceTab = (typeof SUB_TABS)[number]

export function AudienceSection(): JSX.Element {
    const { sub } = usePrototypeParams()
    const active: AudienceTab = (SUB_TABS as readonly string[]).includes(sub) ? (sub as AudienceTab) : 'recipients'
    return (
        <div className="flex flex-col gap-3" data-attr="prototype-audience">
            <LemonTabs<AudienceTab>
                size="small"
                activeKey={active}
                onChange={(next) => setPrototypeParams({ sub: next === 'recipients' ? '' : next })}
                data-attr="prototype-audience-tabs"
                tabs={[
                    { key: 'recipients', label: 'Recipients', content: <RecipientsTab /> },
                    { key: 'engagement', label: 'Engagement', content: <EngagementTab /> },
                    { key: 'topics', label: 'Topics', content: <OptOutScene /> },
                    { key: 'suppression', label: 'Suppression list', content: <SuppressionScene /> },
                ]}
            />
        </div>
    )
}
