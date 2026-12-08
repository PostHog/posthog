import { useActions, useValues } from 'kea'

import { FilterSearchSubMenu } from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { fullName } from 'lib/utils/strings'
import { userLogic } from 'scenes/userLogic'

import { membersLogic } from '~/models/membersLogic'

/**
 * The "Created by" submenu of a list's filter menu. `idKey` picks the user field the list's API filters on;
 * values stay strings, so each caller converts them for its API.
 */
export function QuillCreatedBySubMenu({
    idKey,
    selected,
    onChange,
    dataAttr,
    optionDataAttr,
}: {
    idKey: 'id' | 'uuid'
    selected: string[]
    onChange: (values: string[]) => void
    dataAttr: string
    optionDataAttr: string
}): JSX.Element {
    const { meFirstMembers, membersLoading } = useValues(membersLogic)
    const { ensureAllMembersLoaded } = useActions(membersLogic)
    const { user } = useValues(userLogic)

    return (
        <FilterSearchSubMenu
            label="Created by"
            allLabel="Any user"
            pluralNoun="people"
            options={meFirstMembers.map((member) => ({
                value: String(member.user[idKey]),
                label: fullName(member.user) || member.user.email,
                // Initials only: the list mounts every member, so images would fetch one avatar per member.
                icon: <QuillPersonAvatar name={fullName(member.user) || member.user.email} size="xs" />,
                hint: member.user.uuid === user?.uuid ? '(you)' : undefined,
            }))}
            selected={selected}
            onChange={onChange}
            loading={membersLoading}
            searchPlaceholder="Search people"
            emptyText="No one matches"
            onOpen={ensureAllMembersLoaded}
            dataAttr={dataAttr}
            optionDataAttr={optionDataAttr}
            className="ph-no-capture"
        />
    )
}
