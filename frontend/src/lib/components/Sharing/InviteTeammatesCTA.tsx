import { useActions, useValues } from 'kea'

import { IconPlusSmall } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { OrganizationMembershipLevel } from 'lib/constants'
import { inviteLogic } from 'lib/logic/inviteLogic'
import { eventUsageLogic } from 'lib/utils/eventUsageLogic'
import { organizationLogic } from 'scenes/organizationLogic'

export function InviteTeammatesCTA({ dashboardId }: { dashboardId: number }): JSX.Element {
    const { showInviteModal } = useActions(inviteLogic)
    const { reportInviteMembersButtonClicked } = useActions(eventUsageLogic)
    const { currentOrganization } = useValues(organizationLogic)

    const restrictionReason = useRestrictedArea({
        minimumAccessLevel: OrganizationMembershipLevel.Admin,
        scope: RestrictionScope.Organization,
    })
    const userCannotInvite = restrictionReason && !currentOrganization?.members_can_invite

    return (
        <div>
            <h3>Invite teammates</h3>
            <p className="text-secondary mb-2">Teammates need to join your organization to see this dashboard.</p>
            <LemonButton
                type="secondary"
                icon={<IconPlusSmall />}
                onClick={() => {
                    showInviteModal('dashboard_sharing', dashboardId)
                    reportInviteMembersButtonClicked('dashboard_sharing')
                }}
                disabledReason={userCannotInvite ? 'Only organization admins can invite new members' : undefined}
                data-attr="dashboard-sharing-invite-teammates"
            >
                Invite teammates
            </LemonButton>
        </div>
    )
}
