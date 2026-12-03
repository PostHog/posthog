import { useActions, useValues } from 'kea'

import { LemonBanner, Spinner } from '@posthog/lemon-ui'

import { exclusiveMembershipLogic } from './exclusiveMembershipLogic'

export function MembersInOtherOrganizations(): JSX.Element {
    const { membersInOtherOrganizations, loadFailed } = useValues(exclusiveMembershipLogic)
    const { loadMembersInOtherOrganizations } = useActions(exclusiveMembershipLogic)

    if (loadFailed) {
        return (
            <LemonBanner
                type="error"
                action={{ children: 'Try again', onClick: loadMembersInOtherOrganizations }}
                data-attr="org-exclusive-membership-load-failed"
            >
                Couldn't load the members who belong to other organizations. Try again, and if it keeps happening
                contact support.
            </LemonBanner>
        )
    }

    if (membersInOtherOrganizations === null) {
        return (
            <div className="flex items-center gap-2">
                <Spinner className="text-lg" />
                <span className="text-muted text-sm">Loading members...</span>
            </div>
        )
    }

    if (membersInOtherOrganizations.length === 0) {
        return <p className="text-muted text-sm m-0">No members belong to other organizations.</p>
    }

    return (
        <div className="flex flex-col gap-2">
            <p className="text-sm m-0">
                These members joined other organizations before this setting was on. They keep those memberships.
            </p>
            <ul className="flex flex-col gap-1 m-0 p-0 list-none" data-attr="org-exclusive-membership-members">
                {membersInOtherOrganizations.map((member) => (
                    <li key={member.uuid} className="text-sm">
                        <span className="font-semibold">{member.first_name || member.email}</span>
                        {member.first_name ? <span className="text-muted"> {member.email}</span> : null}
                    </li>
                ))}
            </ul>
        </div>
    )
}
