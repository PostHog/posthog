import { InviteAccessSummary } from 'lib/logic/inviteAccessSummary'
import { InviteRowState } from 'lib/logic/inviteLogic'

import { InviteAccessOverview } from './InviteAccessOverview'

export function InviteAccessDefaults({
    invitesToSend,
    inviteAccessSummaries,
}: {
    invitesToSend: InviteRowState[]
    inviteAccessSummaries: InviteAccessSummary[]
}): JSX.Element {
    const filledIndexes = invitesToSend.flatMap((invite, index) => (invite.target_email ? [index] : []))
    const indexes = filledIndexes.length ? filledIndexes : [0]

    // Invites with the same level and project access get the same access, so they share one overview.
    const groups = new Map<string, { summary: InviteAccessSummary; emails: string[] }>()
    for (const index of indexes) {
        const summary = inviteAccessSummaries[index]
        const key = JSON.stringify(summary)
        const group = groups.get(key) ?? { summary, emails: [] }
        group.emails.push(invitesToSend[index].target_email)
        groups.set(key, group)
    }

    return (
        <div className="mt-4 flex flex-col gap-2" data-attr="invite-access-defaults">
            <b>Access</b>
            {[...groups.values()].map(({ summary, emails }, groupIndex) => (
                <div key={groupIndex} className="flex flex-col gap-2 border rounded-md p-3">
                    {groups.size > 1 && <strong className="truncate">{emails.join(', ')}</strong>}
                    <InviteAccessOverview summary={summary} />
                </div>
            ))}
        </div>
    )
}
