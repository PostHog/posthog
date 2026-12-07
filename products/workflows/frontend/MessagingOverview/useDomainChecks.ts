import { useActions, useValues } from 'kea'

import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { teamLogic } from 'scenes/teamLogic'

import { messagingChannelsLogic } from './messagingChannelsLogic'

/** Starts the domain DNS checks when a surface that shows them mounts, so they run only once someone looks. */
export function useDomainChecks(): void {
    const { currentTeamId } = useValues(teamLogic)
    const { ensureDomainStatuses } = useActions(messagingChannelsLogic)
    useOnMountEffect(() => {
        if (currentTeamId) {
            ensureDomainStatuses(currentTeamId)
        }
    })
}
