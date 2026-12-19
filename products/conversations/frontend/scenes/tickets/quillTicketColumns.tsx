import { Badge, Button, type DataTableProps, Spinner, Text } from '@posthog/quill'

import { QuillTagsCell } from 'lib/components/QuillTagsCell/QuillTagsCell'
import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { cn } from 'lib/utils/css-classes'

import { ticketStatusBadgeVariant } from '../../components/QuillSidePanel/ticketStatusBadgeVariant'
import { QuillTicketAssignee } from '../../components/QuillTicketAssignee/QuillTicketAssignee'
import { QuillTicketChannel } from '../../components/QuillTicketChannel/QuillTicketChannel'
import { QuillTicketLastMessage } from '../../components/QuillTicketLastMessage/QuillTicketLastMessage'
import { QuillTicketPerson } from '../../components/QuillTicketPerson/QuillTicketPerson'
import { getSlaState } from '../../components/SlaDisplay/SlaDisplay'
import {
    type AITriageTagType,
    type Ticket,
    type TicketPriority,
    aiTriageProcessingLabel,
    statusOptionsWithoutAll,
    ticketListAiTriage,
} from '../../types'
import type { TicketColumnKey } from './ticketColumns'

type QuillTicketColumn = DataTableProps<Ticket, unknown>['columns'][number]

const AI_TRIAGE_BADGE_VARIANT: Record<AITriageTagType, 'success' | 'warning' | 'destructive' | 'default'> = {
    success: 'success',
    warning: 'warning',
    danger: 'destructive',
    default: 'default',
}

const PRIORITY_BADGE_VARIANT: Record<TicketPriority, 'destructive' | 'warning' | 'info' | 'default'> = {
    critical: 'destructive',
    high: 'warning',
    medium: 'info',
    low: 'default',
}

const SLA_CLASS_NAME = {
    breached: 'text-destructive-foreground',
    'at-risk': 'text-warning-foreground',
    'on-track': 'text-success-foreground',
} as const

const STATUS_LABEL = Object.fromEntries(statusOptionsWithoutAll.map((option) => [option.value, option.label]))

function EmptyCell(): JSX.Element {
    return (
        <Text size="xs" variant="muted" render={<span />}>
            –
        </Text>
    )
}

function Timestamp({ time }: { time: string | null | undefined }): JSX.Element {
    return time ? (
        <Text size="xs" variant="muted" render={<span />} className="whitespace-nowrap">
            <TZLabel time={time} />
        </Text>
    ) : (
        <EmptyCell />
    )
}

/** Quill column definitions for the tickets list, keyed like the LemonTable ones in `ticketColumns`. */
export function quillTicketColumns(ticketUrl: (ticket: Ticket) => string): Record<TicketColumnKey, QuillTicketColumn> {
    return {
        ticket_number: {
            id: 'ticket_number',
            accessorKey: 'ticket_number',
            header: 'Ticket',
            meta: { sortDataAttr: 'support-tickets-sort-ticket-number' },
            cell: ({ row }) => (
                // A real link, so cmd-click and middle-click open the ticket in a new tab.
                <Button
                    variant="link-muted"
                    size="sm"
                    nativeButton={false}
                    render={<LinkPrimitive to={ticketUrl(row.original)} />}
                    className="font-mono tabular-nums"
                >
                    {row.original.ticket_number}
                </Button>
            ),
        },
        customer: {
            id: 'customer',
            header: 'Person',
            enableSorting: false,
            cell: ({ row }) => (
                <div className="w-44">
                    <QuillTicketPerson ticket={row.original} />
                </div>
            ),
        },
        last_message: {
            id: 'last_message',
            header: 'Last message',
            enableSorting: false,
            meta: { expand: true },
            cell: ({ row }) => (
                <div className="min-w-64 max-w-xl">
                    <QuillTicketLastMessage ticket={row.original} />
                </div>
            ),
        },
        status: {
            id: 'status',
            header: 'Status',
            enableSorting: false,
            cell: ({ row }) => (
                <span className="flex items-center gap-1 whitespace-nowrap">
                    <Badge variant={ticketStatusBadgeVariant(row.original.status)}>
                        {STATUS_LABEL[row.original.status] ?? row.original.status}
                    </Badge>
                    {row.original.snoozed_until && (
                        <Text size="xs" variant="muted" render={<span />}>
                            <TZLabel time={row.original.snoozed_until} title="Snoozed until" showSeconds>
                                <span>Snoozed</span>
                            </TZLabel>
                        </Text>
                    )}
                </span>
            ),
        },
        ai_triage: {
            id: 'ai_triage',
            header: 'AI status',
            enableSorting: false,
            cell: ({ row }) => {
                const display = ticketListAiTriage(row.original.ai_triage)
                if (display.kind === 'empty') {
                    return <EmptyCell />
                }
                if (display.kind === 'processing') {
                    return (
                        <Text size="xs" variant="muted" render={<span />} className="flex items-center gap-1">
                            <Spinner />
                            {aiTriageProcessingLabel}
                        </Text>
                    )
                }
                return (
                    <Badge variant={AI_TRIAGE_BADGE_VARIANT[display.tagType]} className="whitespace-nowrap">
                        {display.label}
                    </Badge>
                )
            },
        },
        priority: {
            id: 'priority',
            header: 'Priority',
            enableSorting: false,
            cell: ({ row }) =>
                row.original.priority ? (
                    <Badge variant={PRIORITY_BADGE_VARIANT[row.original.priority]} className="capitalize">
                        {row.original.priority}
                    </Badge>
                ) : (
                    <EmptyCell />
                ),
        },
        sla_due_at: {
            id: 'sla_due_at',
            accessorKey: 'sla_due_at',
            header: 'SLA',
            meta: { sortDataAttr: 'support-tickets-sort-sla' },
            cell: ({ row }) =>
                row.original.sla_due_at ? (
                    <Text
                        size="xs"
                        weight="medium"
                        render={<span />}
                        className={cn('whitespace-nowrap', SLA_CLASS_NAME[getSlaState(row.original.sla_due_at)])}
                    >
                        <TZLabel time={row.original.sla_due_at} />
                    </Text>
                ) : (
                    <EmptyCell />
                ),
        },
        assignee: {
            id: 'assignee',
            header: 'Assignee',
            enableSorting: false,
            cell: ({ row }) => (
                <div className="w-36">
                    <QuillTicketAssignee assignee={row.original.assignee} />
                </div>
            ),
        },
        channel: {
            id: 'channel',
            header: 'Channel',
            enableSorting: false,
            cell: ({ row }) => (
                <div className="w-36">
                    <QuillTicketChannel ticket={row.original} />
                </div>
            ),
        },
        tags: {
            id: 'tags',
            header: 'Tags',
            enableSorting: false,
            cell: ({ row }) => (
                // A fixed width and one line, so a ticket with many tags never makes its row taller.
                <div className="w-52 overflow-hidden">
                    <QuillTagsCell tags={row.original.tags ?? []} />
                </div>
            ),
        },
        created_at: {
            id: 'created_at',
            accessorKey: 'created_at',
            header: 'Created',
            meta: { sortDataAttr: 'support-tickets-sort-created' },
            cell: ({ row }) => <Timestamp time={row.original.created_at} />,
        },
        updated_at: {
            id: 'updated_at',
            accessorKey: 'updated_at',
            header: 'Updated',
            meta: { align: 'right', sortDataAttr: 'support-tickets-sort-updated' },
            cell: ({ row }) => <Timestamp time={row.original.updated_at} />,
        },
    }
}
