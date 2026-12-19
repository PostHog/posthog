import { useValues } from 'kea'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { projectLogic } from 'scenes/projectLogic'
import { teamLogic } from 'scenes/teamLogic'

import { hasDeliverableSender } from '../../Workflows/hogflows/steps/email/emailStepVariants'
import { BroadcastSandboxTestOffer } from './BroadcastSandboxTestOffer'

export function BroadcastSandboxTest({ onSetUpDomain }: { onSetUpDomain: () => void }): JSX.Element | null {
    const { integrations } = useValues(integrationsLogic)
    const { currentTeamId } = useValues(teamLogic)
    const { currentProjectId } = useValues(projectLogic)

    if (hasDeliverableSender(integrations) !== false || currentTeamId !== currentProjectId) {
        return null
    }
    return <BroadcastSandboxTestOffer onSetUpDomain={onSetUpDomain} />
}
