import { useActions, useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { LemonButton, LemonButtonProps, LemonDropdown, LemonDropdownProps, LemonInput } from '@posthog/lemon-ui'

import { quillButtonVariant } from 'lib/lemon-ui/LemonButton/quillButtonVariant'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { fullName } from 'lib/utils/strings'

import { membersLogic } from '~/models/membersLogic'
import { UserBasicType } from '~/types'

import type { MembersListUserType } from 'products/platform_features/frontend/generated/api.schemas'

import { MemberSelectOptions } from './MemberSelectOptions'
import { QuillMemberSelect } from './QuillMemberSelect'

export type MemberSelectProps = {
    userType?: MembersListUserType
    defaultLabel?: string
    allowNone?: boolean
    extraOptions?: { label: string; onClick: () => void }[]
    options?: { uuid: string; name: string; email: string; trailing?: string | number }[]
    optionsLoading?: boolean
    onSearch?: (query: string) => void
    onSelectOption?: (uuid: string, name: string) => void
    // NOTE: Trying to cover a lot of different cases - if string we assume uuid, if number we assume id
    value: string | number | null
    excludedMembers?: (string | number)[]
    onChange: (value: UserBasicType | null) => void
    children?: (selectedUser: UserBasicType | null) => LemonDropdownProps['children']
}

export function MemberSelect({
    userType,
    defaultLabel = 'Any user',
    allowNone = true,
    extraOptions = [],
    options,
    optionsLoading,
    onSearch,
    onSelectOption,
    value,
    excludedMembers = [],
    onChange,
    children,
    ...buttonProps
}: MemberSelectProps & Pick<LemonButtonProps, 'type' | 'size'>): JSX.Element {
    const { me, selectableMembers, meFirstMembers, search, membersLoading } = useValues(membersLogic({ userType }))
    const { ensureAllMembersLoaded, setSearch } = useActions(membersLogic({ userType }))
    const [showPopover, setShowPopover] = useState(false)
    const [optionSearch, setOptionSearch] = useState('')
    const quillSurface = useQuillSurface()
    const searchValue = options ? optionSearch : search

    const changeSearch = (query: string): void => {
        if (options) {
            setOptionSearch(query)
            onSearch?.(query)
        } else {
            setSearch(query)
        }
    }

    const propToCompare = typeof value === 'string' ? 'uuid' : 'id'

    const selectedMemberAsUser = useMemo(() => {
        if (!value) {
            return null
        }
        return meFirstMembers.find((member) => member.user[propToCompare] === value)?.user ?? null
    }, [value, meFirstMembers, propToCompare])

    // Load members when a value is set even before the popover opens, so a value pre-populated
    // from the URL resolves to a name rather than falling back to the default label.
    useEffect(() => {
        if (value && !selectedMemberAsUser && !options) {
            ensureAllMembersLoaded()
        }
    }, [value]) // oxlint-disable-line react-hooks/exhaustive-deps

    const handleVisibilityChange = (visible: boolean): void => {
        setShowPopover(visible)
        if (searchValue && !options) {
            changeSearch('')
        }
        if (visible && !options) {
            ensureAllMembersLoaded()
        }
    }

    const closeAfterSelection = (): void => {
        if (options && searchValue) {
            changeSearch('')
        }
        handleVisibilityChange(false)
    }

    const _onChange = (value: UserBasicType | null): void => {
        closeAfterSelection()
        onChange(value)
    }

    const members = showPopover && !options ? selectableMembers(excludedMembers, propToCompare) : []

    // A custom trigger is Lemon markup, so those callers keep the Lemon dropdown.
    if (quillSurface && !children) {
        return (
            <QuillMemberSelect
                open={showPopover}
                onOpenChange={handleVisibilityChange}
                searchValue={searchValue}
                onSearchChange={changeSearch}
                members={members}
                options={options}
                optionsLoading={optionsLoading}
                membersLoading={membersLoading}
                extraOptions={extraOptions}
                allowNone={allowNone}
                defaultLabel={defaultLabel}
                currentUserUuid={me?.user.uuid}
                selectedUser={selectedMemberAsUser}
                onChange={_onChange}
                onSelectOption={onSelectOption}
                onClose={closeAfterSelection}
                variant={quillButtonVariant(buttonProps.type ?? 'secondary')}
            />
        )
    }

    return (
        <LemonDropdown
            closeOnClickInside={false}
            visible={showPopover}
            matchWidth={false}
            placement="bottom-start"
            actionable
            onVisibilityChange={handleVisibilityChange}
            overlay={
                showPopover ? (
                    <div className="max-w-100 deprecated-space-y-2">
                        <LemonInput
                            type="search"
                            placeholder="Search"
                            autoFocus
                            value={searchValue}
                            onChange={changeSearch}
                            fullWidth
                        />
                        <MemberSelectOptions
                            extraOptions={extraOptions}
                            allowNone={allowNone}
                            defaultLabel={defaultLabel}
                            members={members}
                            currentUserUuid={me?.user.uuid}
                            options={options}
                            optionsLoading={optionsLoading}
                            membersLoading={membersLoading}
                            searchValue={searchValue}
                            onChange={_onChange}
                            onSelectOption={onSelectOption}
                            onClose={closeAfterSelection}
                        />
                    </div>
                ) : null
            }
        >
            {children ? (
                children(selectedMemberAsUser)
            ) : (
                <LemonButton size="small" type="secondary" {...buttonProps}>
                    {selectedMemberAsUser ? (
                        <span>
                            {fullName(selectedMemberAsUser)}
                            {me?.user.uuid === selectedMemberAsUser.uuid ? ` (you)` : ''}
                        </span>
                    ) : (
                        defaultLabel
                    )}
                </LemonButton>
            )}
        </LemonDropdown>
    )
}
