import { useValues } from 'kea'

import { inviteLogic } from 'lib/logic/inviteLogic'

import { InviteAccessOverview } from './InviteAccessOverview'
import { ProjectAccessSelector } from './ProjectAccessSelector'

export function InviteAccessStep(): JSX.Element {
    const { invitesToSend, inviteAccessSummaries } = useValues(inviteLogic)

    return (
        <div className="flex flex-col gap-4" data-attr="invite-access-step">
            {invitesToSend.map((invite, index) =>
                invite.target_email ? (
                    <div key={index} className="flex flex-col gap-3 bg-surface-secondary p-4 rounded-md">
                        <strong className="truncate">{invite.target_email}</strong>
                        <InviteAccessOverview summary={inviteAccessSummaries[index]} />
                        <ProjectAccessSelector inviteIndex={index} />
                    </div>
                ) : null
            )}
        </div>
    )
}
