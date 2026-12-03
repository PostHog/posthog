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
import { urls } from 'scenes/urls'

import { QuillTicketAssignee } from '../QuillTicketAssignee/QuillTicketAssignee'
import { type AssigneeOption, memberAssigneeOption, roleAssigneeOption } from './assigneeOptions'
import { assigneeSelectLogic } from './assigneeSelectLogic'
import { type TicketAssignee, encodeAssigneeEntry } from './types'

function AssigneeOptionItem({ option, suffix }: { option: AssigneeOption; suffix?: string }): JSX.Element {
    return (
        <DropdownMenuRadioItem value={option.value} label={[option.name, option.email].filter(Boolean).join(' ')}>
            <QuillPersonAvatar name={option.name} email={option.email} size="xs" />
            <span className="truncate">{option.name}</span>
            {suffix ? <span className="shrink-0 text-muted-foreground">{suffix}</span> : null}
        </DropdownMenuRadioItem>
    )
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

    const you = currentUserMember ? memberAssigneeOption(currentUserMember) : null
    const roleOptions = roles.map(roleAssigneeOption)
    const peopleOptions = otherFilteredMembers.map(memberAssigneeOption)
    const byValue = new Map(
        [you, ...roleOptions, ...peopleOptions].flatMap((option) => (option ? [[option.value, option.assignee]] : []))
    )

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
                            value={assignee ? encodeAssigneeEntry(assignee) : ''}
                            onValueChange={(value: string) => onChange(byValue.get(value) ?? null)}
                        >
                            {you ? <AssigneeOptionItem option={you} suffix="(you)" /> : null}
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>Roles</DropdownMenuLabel>
                                {rolesLoading && roleOptions.length === 0 ? (
                                    <Skeleton className="m-1 h-6" />
                                ) : (
                                    roleOptions.map((option) => (
                                        <AssigneeOptionItem key={option.value} option={option} />
                                    ))
                                )}
                            </DropdownMenuGroup>
                            <DropdownMenuGroup>
                                <DropdownMenuLabel>People</DropdownMenuLabel>
                                {membersLoading && peopleOptions.length === 0 ? (
                                    <Skeleton className="m-1 h-6" />
                                ) : (
                                    peopleOptions.map((option) => (
                                        <AssigneeOptionItem key={option.value} option={option} />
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
