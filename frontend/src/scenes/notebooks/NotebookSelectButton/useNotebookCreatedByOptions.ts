import { useValues } from 'kea'
import { useMemo } from 'react'

import { fullName } from 'lib/utils/strings'
import { userLogic } from 'scenes/userLogic'

import { membersLogic } from '~/models/membersLogic'

export const ANY_NOTEBOOK_CREATOR = 'any'

/** The "Created by" choices of a notebook list: anyone, then the current user as "Me", then the other members. */
export function useNotebookCreatedByOptions(): { value: string; label: string }[] {
    const { meFirstMembers } = useValues(membersLogic)
    const { user } = useValues(userLogic)

    return useMemo(
        () => [
            { value: ANY_NOTEBOOK_CREATOR, label: 'Any user' },
            ...meFirstMembers.map(({ user: member }) => ({
                value: member.uuid,
                label: member.uuid === user?.uuid ? 'Me' : fullName(member),
            })),
        ],
        [meFirstMembers, user]
    )
}
