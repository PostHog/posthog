import { useActions, useValues } from 'kea'

import { Button, Item, ItemActions, ItemContent, ItemDescription, Skeleton, Text } from '@posthog/quill'

import { exclusiveMembershipLogic } from './exclusiveMembershipLogic'

export function QuillMembersInOtherOrganizations(): JSX.Element {
    const {
        membersInOtherOrganizations,
        hasMoreMembersInOtherOrganizations,
        loadedMembersInOtherOrganizationsLoading,
        loadFailed,
    } = useValues(exclusiveMembershipLogic)
    const { loadMembersInOtherOrganizations, loadMoreMembersInOtherOrganizations } =
        useActions(exclusiveMembershipLogic)

    if (loadFailed) {
        return (
            <Item tone="destructive" size="sm" data-attr="org-exclusive-membership-load-failed">
                <ItemContent>
                    <ItemDescription>
                        Couldn't load the members who belong to other organizations. Try again, and if it keeps
                        happening contact support.
                    </ItemDescription>
                </ItemContent>
                <ItemActions>
                    <Button variant="outline" onClick={loadMembersInOtherOrganizations}>
                        Try again
                    </Button>
                </ItemActions>
            </Item>
        )
    }

    if (membersInOtherOrganizations === null) {
        return (
            <div className="flex flex-col gap-2">
                <Skeleton className="h-6" />
                <Skeleton className="h-6" />
            </div>
        )
    }

    if (membersInOtherOrganizations.length === 0) {
        return (
            <Text size="xs" variant="muted" render={<p className="m-0" />}>
                No members belong to other organizations.
            </Text>
        )
    }

    return (
        <div className="flex flex-col gap-2">
            <Text size="sm" render={<p className="m-0" />}>
                These members joined other organizations before this setting was on. They keep those memberships.
            </Text>
            <ul
                className="ph-replay-block flex flex-col gap-1 m-0 p-0 list-none"
                data-attr="org-exclusive-membership-members"
            >
                {membersInOtherOrganizations.map((member) => (
                    <li key={member.uuid}>
                        <Text size="sm">{member.first_name || member.email}</Text>
                        {member.first_name ? (
                            <Text size="sm" variant="muted">
                                {' '}
                                {member.email}
                            </Text>
                        ) : null}
                    </li>
                ))}
            </ul>
            {hasMoreMembersInOtherOrganizations ? (
                <div>
                    <Button
                        variant="outline"
                        disabled={loadedMembersInOtherOrganizationsLoading}
                        onClick={loadMoreMembersInOtherOrganizations}
                        data-attr="org-exclusive-membership-load-more"
                    >
                        Load more
                    </Button>
                </div>
            ) : null}
        </div>
    )
}
