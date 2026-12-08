import { useActions, useValues } from 'kea'

import { LemonDropdown } from '@posthog/lemon-ui'

import { LemonButton } from 'lib/lemon-ui/LemonButton'

import { membersLogic } from '~/models/membersLogic'

import { MemberSelectMultipleOptions } from './MemberSelectMultipleOptions'
import { useMemberFilterClearAction } from './useMemberFilterClearAction'

export type MemberSelectMultiplePopoverProps = {
    excludeServiceAccounts?: boolean
    /** Currently selected member user ids. */
    value: number[]
    onChange: (value: number[]) => void
    /** Trigger button label, also used in the "<label> you" / "<label> (N)" summaries. */
    label?: string
    /** When true, the trigger appears borderless (alt status) while nothing is selected. */
    borderless?: boolean
}

/**
 * Multi-select of organization members rendered as a labeled dropdown with a searchable,
 * checkbox member list. Shared by the dashboards and insights "Created by" filters.
 *
 * For a single-select member picker use `MemberSelect`; for a chip-style multi-select input
 * use `MemberSelectMultiple`.
 */
export function MemberSelectMultiplePopover({
    excludeServiceAccounts = false,
    value,
    onChange,
    label = 'Created by',
    borderless = false,
}: MemberSelectMultiplePopoverProps): JSX.Element {
    const { me } = useValues(membersLogic({ excludeServiceAccounts }))
    const { ensureAllMembersLoaded, setSearch } = useActions(membersLogic({ excludeServiceAccounts }))

    const hasSelection = value.length > 0
    const isFilteredToCurrentUser = hasSelection && value.length === 1 && value[0] === me?.user.id
    const { triggerRef, sideAction } = useMemberFilterClearAction(hasSelection, () => onChange([]))

    return (
        <LemonDropdown
            closeOnClickInside={false}
            matchWidth={false}
            placement="bottom-end"
            actionable
            overflowHidden
            onVisibilityChange={(visible) => {
                if (visible) {
                    ensureAllMembersLoaded()
                    setSearch('')
                }
            }}
            overlay={
                <MemberSelectMultipleOptions
                    excludeServiceAccounts={excludeServiceAccounts}
                    value={value}
                    onChange={onChange}
                />
            }
        >
            <LemonButton
                ref={triggerRef}
                size="small"
                type="secondary"
                status={borderless && !hasSelection ? 'alt' : 'default'}
                active={hasSelection}
                sideAction={sideAction}
            >
                {isFilteredToCurrentUser ? `${label} you` : hasSelection ? `${label} (${value.length})` : label}
            </LemonButton>
        </LemonDropdown>
    )
}
