import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconChevronDown, IconX } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuEmpty,
    DropdownMenuFilterProvider,
    DropdownMenuGroup,
    DropdownMenuInput,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuList,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Skeleton,
} from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { fullName } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import { QuillTicketAssignee } from '../QuillTicketAssignee/QuillTicketAssignee'
import { assigneeSelectLogic } from './assigneeSelectLogic'
import { type TicketAssignee, toTicketAssignee } from './types'

function optionValue(assignee: NonNullable<TicketAssignee>): string {
    return `${assignee.type}:${assignee.id}`
}

export function QuillAssigneeSelect({
    assignee,
    onChange,
    disabledReason,
}: {
    assignee: TicketAssignee
    onChange: (assignee: TicketAssignee) => void
    disabledReason?: string
}): JSX.Element {
    const { roles, currentUserMember, otherFilteredMembers, rolesLoading, membersLoading } =
        useValues(assigneeSelectLogic)
    const { ensureAssigneeTypesLoaded } = useActions(assigneeSelectLogic)

    const select = (value: string): void => {
        const [type, id] = value.split(/:(.*)/s)
        onChange(toTicketAssignee({ type: type as 'user' | 'role', id }))
    }

    return (
        <DropdownMenuFilterProvider autoHighlight>
            <DropdownMenu
                onOpenChange={(open) => {
                    if (open) {
                        ensureAssigneeTypesLoaded()
                    }
                }}
            >
                <DropdownMenuTrigger
                    render={
                        <Button
                            variant="outline"
                            size="sm"
                            disabledReason={disabledReason}
                            className="max-w-full"
                            data-attr="ticket-assignee-select"
                        />
                    }
                >
                    <QuillTicketAssignee assignee={assignee ?? undefined} />
                    <IconChevronDown />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="max-w-80">
                    <DropdownMenuInput autoFocus placeholder="Search" aria-label="Search people and roles" />
                    <DropdownMenuEmpty>No one matches</DropdownMenuEmpty>
                    <DropdownMenuList className="max-h-80 overflow-y-auto scroll-mask-y-4 scroll-py-4">
                        {assignee ? (
                            <DropdownMenuItem label="Remove assignee" onClick={() => onChange(null)}>
                                <IconX />
                                Remove assignee
                            </DropdownMenuItem>
                        ) : null}
                        <DropdownMenuRadioGroup
                            value={assignee ? optionValue(assignee) : ''}
                            onValueChange={(value: string) => select(value)}
                        >
                            {currentUserMember ? (
                                <DropdownMenuRadioItem
                                    value={`user:${currentUserMember.user.id}`}
                                    label={`${fullName(currentUserMember.user)} ${currentUserMember.user.email}`}
                                >
                                    <QuillPersonAvatar
                                        name={fullName(currentUserMember.user)}
                                        email={currentUserMember.user.email}
                                        size="xs"
                                    />
                                    <span className="truncate">{fullName(currentUserMember.user)}</span>
                                    <span className="shrink-0 text-muted-foreground">(you)</span>
                                </DropdownMenuRadioItem>
                            ) : null}
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>Roles</DropdownMenuLabel>
                                {rolesLoading && roles.length === 0 ? (
                                    <Skeleton className="m-1 h-6" />
                                ) : (
                                    roles.map((role) => (
                                        <DropdownMenuRadioItem
                                            key={role.id}
                                            value={`role:${role.id}`}
                                            label={role.name}
                                        >
                                            <QuillPersonAvatar name={role.name} size="xs" />
                                            <span className="truncate">{role.name}</span>
                                        </DropdownMenuRadioItem>
                                    ))
                                )}
                            </DropdownMenuGroup>
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>People</DropdownMenuLabel>
                                {membersLoading && otherFilteredMembers.length === 0 ? (
                                    <Skeleton className="m-1 h-6" />
                                ) : (
                                    otherFilteredMembers.map((member) => (
                                        <DropdownMenuRadioItem
                                            key={member.user.id}
                                            value={`user:${member.user.id}`}
                                            label={`${fullName(member.user)} ${member.user.email}`}
                                        >
                                            <QuillPersonAvatar
                                                name={fullName(member.user)}
                                                email={member.user.email}
                                                size="xs"
                                            />
                                            <span className="truncate">{fullName(member.user)}</span>
                                        </DropdownMenuRadioItem>
                                    ))
                                )}
                            </DropdownMenuGroup>
                        </DropdownMenuRadioGroup>
                    </DropdownMenuList>
                    {!rolesLoading && roles.length === 0 ? (
                        <>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem onClick={() => router.actions.push(urls.settings('organization-roles'))}>
                                Create role
                            </DropdownMenuItem>
                        </>
                    ) : null}
                </DropdownMenuContent>
            </DropdownMenu>
        </DropdownMenuFilterProvider>
    )
}
