import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconChevronDown, IconPencil, IconX } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Popover,
    PopoverContent,
    PopoverTrigger,
    Separator,
    Text,
} from '@posthog/quill'

import { BulkUpdateTagsForm } from 'lib/components/BulkActions/BulkUpdateTagsForm'
import { pluralize } from 'lib/utils/strings'

import { supportTicketsSceneLogic } from '../../scenes/tickets/supportTicketsSceneLogic'
import { statusOptionsWithoutAll } from '../../types'

/** Floats over the bottom of the tickets list while tickets are selected, with the actions that apply to all of them. */
export function QuillTicketBulkBar(): JSX.Element | null {
    const { selectedTicketIds, selectedTickets, editableSelectedTicketIds, bulkUpdating } =
        useValues(supportTicketsSceneLogic)
    const { bulkUpdateStatus, clearSelectedTickets, loadTickets } = useActions(supportTicketsSceneLogic)
    const [tagsOpen, setTagsOpen] = useState(false)

    const count = selectedTicketIds.length
    if (count === 0) {
        return null
    }

    const skippedCount = count - editableSelectedTicketIds.length
    const noEditableReason =
        editableSelectedTicketIds.length === 0 ? "You don't have edit access to any of the selected tickets" : null
    const sharedStatus = selectedTickets.every((ticket) => ticket.status === selectedTickets[0]?.status)
        ? selectedTickets[0]?.status
        : null

    return (
        // The strip ignores the pointer so the rows under its empty sides stay clickable.
        <div className="pointer-events-none sticky bottom-4 z-10 flex justify-center px-4">
            {/* The scoped quill tokens apply only under data-quill, so the inverted surface needs both attributes. */}
            <div
                data-quill
                data-quill-inverted
                role="toolbar"
                aria-label="Selected tickets"
                className="pointer-events-auto flex flex-wrap items-center gap-2 rounded-lg bg-background px-3 py-2 text-foreground shadow-lg"
                data-attr="support-tickets-bulk-bar"
            >
                <Text size="sm" weight="medium" render={<span aria-live="polite" />}>
                    {`${pluralize(count, 'ticket')} selected`}
                </Text>
                {skippedCount > 0 && editableSelectedTicketIds.length > 0 && (
                    <Text size="sm" variant="muted" render={<span />}>
                        {`${skippedCount} you can't edit will be skipped`}
                    </Text>
                )}
                <Separator orientation="vertical" className="mx-1 h-5" />
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={
                            <Button
                                variant="outline"
                                loading={bulkUpdating}
                                disabledReason={noEditableReason}
                                data-attr="support-tickets-bulk-status"
                            />
                        }
                    >
                        Mark as
                        <IconChevronDown />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent side="top">
                        {statusOptionsWithoutAll.map((option) => (
                            <DropdownMenuItem
                                key={option.value}
                                disabledReason={
                                    option.value === sharedStatus
                                        ? `Every selected ticket is already ${option.label.toLowerCase()}`
                                        : null
                                }
                                onClick={() => bulkUpdateStatus(editableSelectedTicketIds, option.value)}
                            >
                                {option.label}
                            </DropdownMenuItem>
                        ))}
                    </DropdownMenuContent>
                </DropdownMenu>
                <Popover open={tagsOpen} onOpenChange={setTagsOpen}>
                    <PopoverTrigger
                        render={
                            <Button
                                variant="outline"
                                disabledReason={noEditableReason}
                                data-attr="support-tickets-bulk-tags"
                            />
                        }
                    >
                        <IconPencil />
                        Update tags…
                    </PopoverTrigger>
                    <PopoverContent side="top" className="w-80">
                        <BulkUpdateTagsForm
                            resource="conversations/tickets"
                            selectedIds={editableSelectedTicketIds}
                            onClose={() => setTagsOpen(false)}
                            onSuccess={() => {
                                clearSelectedTickets()
                                loadTickets()
                            }}
                        />
                    </PopoverContent>
                </Popover>
                <Button
                    size="icon"
                    variant="outline"
                    aria-label="Clear selection"
                    tooltip="Clear selection"
                    onClick={clearSelectedTickets}
                    data-attr="support-tickets-bulk-clear"
                >
                    <IconX />
                </Button>
            </div>
        </div>
    )
}
