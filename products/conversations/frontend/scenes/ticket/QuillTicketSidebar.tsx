import { useValues } from 'kea'
import { type CSSProperties, useRef, useState } from 'react'

import { IconCopy, IconExternal, IconTrash } from '@posthog/icons'
import {
    Badge,
    Button,
    Card,
    CardAction,
    CardContent,
    CardHeader,
    CardTitle,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Spinner,
    Text,
} from '@posthog/quill'

import { ObjectTags } from 'lib/components/ObjectTags/ObjectTags'
import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { QuillResizer } from 'lib/components/QuillResizer/QuillResizer'
import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { cn } from 'lib/utils/css-classes'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { urls } from 'scenes/urls'

import { asDisplay } from 'products/persons/frontend/person-utils'

import { QuillAssigneeSelect } from '../../components/Assignee/QuillAssigneeSelect'
import { ComposeTicketButton } from '../../components/ComposeTicket/ComposeTicketButton'
import { IdentityBadge } from '../../components/IdentityBadge/IdentityBadge'
import { QuillTicketChannel } from '../../components/QuillTicketChannel/QuillTicketChannel'
import { getSlaState } from '../../components/SlaDisplay/SlaDisplay'
import { SupportTicketSidebarWidgets } from '../../components/SupportTicketSidebarWidgets/SupportTicketSidebarWidgets'
import { type TicketPriority, type TicketStatus, priorityOptions, statusOptionsWithoutAll } from '../../types'
import { QuillDeleteTicketDialog } from './QuillDeleteTicketDialog'
import { QuillTicketSnooze } from './QuillTicketSnooze'
import { personDistinctIdForTicket, ticketPerson } from './ticketPerson'
import type { TicketSidebarProps } from './TicketSidebar'
import { useTicketSidebar } from './useTicketSidebar'

// Most agents widen the conversation, so the sidebar starts narrow and the conversation takes the rest.
const SIDEBAR_DEFAULT_WIDTH = 380
const SIDEBAR_MIN_WIDTH = 300

const SLA_TONE = {
    breached: 'text-destructive-foreground',
    'at-risk': 'text-warning-foreground',
    'on-track': 'text-success-foreground',
} as const

/** One label and value row in the ticket details. */
function DetailRow({ label, children }: { label: string; children: React.ReactNode }): JSX.Element {
    return (
        <div className="flex min-h-7 items-center justify-between gap-4">
            <Text size="xs" variant="muted" render={<dt />} className="shrink-0">
                {label}
            </Text>
            <dd className="m-0 flex min-w-0 justify-end text-right text-xs">{children}</dd>
        </div>
    )
}

export function QuillTicketSidebar({ ticketId, sendDisabledReason, className }: TicketSidebarProps): JSX.Element {
    const sidebar = useTicketSidebar(ticketId)
    const { ticket, user } = sidebar

    const person = ticket ? ticketPerson(ticket) : null
    const personName = ticket && person ? asDisplay(person) : null
    const personEmail = typeof person?.properties?.email === 'string' ? person.properties.email : undefined
    const assignedToMe =
        sidebar.assignee?.type === 'user' && user?.id != null && String(sidebar.assignee.id) === String(user.id)
    const isEmail = ticket?.channel_source === 'email'
    const externalIds = [
        { label: 'Zendesk ID', value: ticket?.zendesk_ticket_id ? `#${ticket.zendesk_ticket_id}` : null },
        {
            label: 'Intercom ID',
            value: ticket?.intercom_conversation_id ? `#${ticket.intercom_conversation_id}` : null,
        },
        { label: 'Pylon ID', value: ticket?.pylon_issue_id || null },
    ].filter((id): id is { label: string; value: string } => !!id.value)

    const [deleteDialogOpen, setDeleteDialogOpen] = useState(false)
    const sidebarRef = useRef<HTMLDivElement>(null)
    const resizerProps: ResizerLogicProps = {
        containerRef: sidebarRef,
        logicKey: 'support-ticket-sidebar-resizer',
        persistent: true,
        placement: 'left',
    }
    const { desiredSize } = useValues(resizerLogic(resizerProps))
    const width = Math.max(desiredSize ?? SIDEBAR_DEFAULT_WIDTH, SIDEBAR_MIN_WIDTH)

    return (
        // Shared pieces inside, such as the tags and the widgets' activity log, take their quill look.
        <QuillSurfaceContext.Provider value={true}>
            <div
                ref={sidebarRef}
                // eslint-disable-next-line react/forbid-dom-props
                style={{ '--ticket-sidebar-width': `${width}px` } as CSSProperties}
                className="relative w-full shrink-0 @min-[48rem]/main-content:h-full @min-[48rem]/main-content:min-h-0 @min-[48rem]/main-content:w-(--ticket-sidebar-width) @min-[48rem]/main-content:max-w-[50%]"
            >
                <QuillResizer
                    resizerProps={resizerProps}
                    aria-label="Resize ticket details"
                    className="absolute inset-y-0 left-0 z-20 hidden @min-[48rem]/main-content:flex"
                    data-attr="ticket-sidebar-resize-handle"
                />
                {/* Stacked under the thread, the page scrolls instead of this column, so the fades are hidden. */}
                <div className="quill-scroll-fade h-full [--quill-scroll-fade-color:var(--scene-layout-background)] @max-[48rem]/main-content:before:hidden! @max-[48rem]/main-content:after:hidden! @min-[48rem]/main-content:min-h-0 @min-[48rem]/main-content:overflow-y-auto">
                    {/* The padding sits inside the scroller, so the fades reach its edges. */}
                    <div className={cn('flex flex-col gap-4', className)}>
                        {ticket?.distinct_id && personName ? (
                            <Card size="sm">
                                <CardHeader>
                                    <CardTitle>Customer</CardTitle>
                                    <CardAction>
                                        <Button
                                            variant="outline"
                                            size="sm"
                                            onClick={() =>
                                                newInternalTab(
                                                    urls.personByDistinctId(personDistinctIdForTicket(ticket))
                                                )
                                            }
                                            data-attr="ticket-view-person"
                                        >
                                            View person
                                            <IconExternal />
                                        </Button>
                                    </CardAction>
                                </CardHeader>
                                <CardContent className="flex flex-wrap items-center gap-2">
                                    <QuillPersonAvatar name={personName} email={personEmail} size="sm" />
                                    <Text size="sm" render={<span />} className="ph-no-capture min-w-0 truncate">
                                        {personName}
                                    </Text>
                                    {personEmail ? (
                                        <Button
                                            size="icon-xs"
                                            aria-label="Copy email"
                                            tooltip="Copy email"
                                            onClick={() => void copyToClipboard(personEmail, 'email')}
                                            data-attr="copy-person-email-button"
                                        >
                                            <IconCopy />
                                        </Button>
                                    ) : null}
                                    <ComposeTicketButton
                                        size="xsmall"
                                        type="tertiary"
                                        iconOnly
                                        distinctId={personDistinctIdForTicket(ticket)}
                                        email={personEmail}
                                    />
                                    <IdentityBadge verified={ticket.identity_verified} />
                                </CardContent>
                            </Card>
                        ) : null}
                        <Card size="sm">
                            <CardHeader>
                                <CardTitle className="flex items-center gap-2">
                                    Ticket info
                                    {sidebar.ticketUpdating ? (
                                        <Spinner className="size-3 text-muted-foreground" />
                                    ) : null}
                                </CardTitle>
                                <CardAction>
                                    <Button
                                        size="sm"
                                        variant="destructive-outline"
                                        disabledReason={sidebar.deleteDisabledReason}
                                        onClick={() => setDeleteDialogOpen(true)}
                                        data-attr="ticket-delete"
                                    >
                                        <IconTrash />
                                        Delete ticket
                                    </Button>
                                </CardAction>
                            </CardHeader>
                            <CardContent>
                                <dl className="m-0 flex flex-col gap-1">
                                    {ticket?.created_at ? (
                                        <DetailRow label="Created">
                                            <TZLabel time={ticket.created_at} />
                                        </DetailRow>
                                    ) : null}
                                    {ticket?.updated_at ? (
                                        <DetailRow label="Updated">
                                            <TZLabel time={ticket.updated_at} />
                                        </DetailRow>
                                    ) : null}
                                    {ticket?.channel_source ? (
                                        <DetailRow label="Channel">
                                            <QuillTicketChannel ticket={ticket} />
                                        </DetailRow>
                                    ) : null}
                                    {isEmail && ticket?.email_subject ? (
                                        <DetailRow label="Subject">
                                            <span className="truncate" title={ticket.email_subject}>
                                                {ticket.email_subject}
                                            </span>
                                        </DetailRow>
                                    ) : null}
                                    {isEmail && ticket?.email_from ? (
                                        <DetailRow label="From">
                                            <span className="truncate" title={ticket.email_from}>
                                                {ticket.email_from}
                                            </span>
                                        </DetailRow>
                                    ) : null}
                                    {isEmail && ticket?.email_to ? (
                                        <DetailRow label="To">
                                            <span className="truncate" title={ticket.email_to}>
                                                {ticket.email_to}
                                            </span>
                                        </DetailRow>
                                    ) : null}
                                    {isEmail && ticket?.cc_participants?.length ? (
                                        <DetailRow label="CC">
                                            <span className="truncate" title={ticket.cc_participants.join(', ')}>
                                                {ticket.cc_participants.join(', ')}
                                            </span>
                                        </DetailRow>
                                    ) : null}
                                    {ticket?.channel_source === 'github' &&
                                    ticket.github_repo &&
                                    ticket.github_issue_number ? (
                                        <DetailRow label="GitHub issue">
                                            <Button
                                                variant="link"
                                                size="sm"
                                                nativeButton={false}
                                                render={
                                                    <LinkPrimitive
                                                        to={`https://github.com/${ticket.github_repo}/issues/${ticket.github_issue_number}`}
                                                        target="_blank"
                                                    />
                                                }
                                                className="max-w-full"
                                            >
                                                <span className="truncate">
                                                    {ticket.github_repo}#{ticket.github_issue_number}
                                                </span>
                                                <IconExternal />
                                            </Button>
                                        </DetailRow>
                                    ) : null}
                                    {externalIds.map((id) => (
                                        <DetailRow key={id.label} label={id.label}>
                                            <Badge className="max-w-full truncate" title={id.value}>
                                                {id.value}
                                            </Badge>
                                        </DetailRow>
                                    ))}
                                    {ticket?.session_context?.current_url ? (
                                        <DetailRow label="Page URL">
                                            <Button
                                                variant="link"
                                                size="sm"
                                                nativeButton={false}
                                                render={
                                                    <LinkPrimitive
                                                        to={ticket.session_context.current_url}
                                                        target="_blank"
                                                    />
                                                }
                                                className="max-w-full"
                                                title={ticket.session_context.current_url}
                                            >
                                                <span className="truncate">{ticket.session_context.current_url}</span>
                                            </Button>
                                        </DetailRow>
                                    ) : null}
                                    <DetailRow label="Status">
                                        <Select
                                            items={statusOptionsWithoutAll}
                                            value={sidebar.status}
                                            onValueChange={(value) => value && sidebar.setStatus(value as TicketStatus)}
                                        >
                                            <SelectTrigger
                                                size="sm"
                                                aria-label="Status"
                                                disabledReason={sendDisabledReason}
                                                data-attr="ticket-status-select"
                                            >
                                                <SelectValue />
                                            </SelectTrigger>
                                            <SelectContent align="end">
                                                {statusOptionsWithoutAll.map((option) => (
                                                    <SelectItem key={option.value} value={option.value}>
                                                        {option.label}
                                                    </SelectItem>
                                                ))}
                                            </SelectContent>
                                        </Select>
                                    </DetailRow>
                                    <DetailRow label="Priority">
                                        <Select
                                            items={priorityOptions}
                                            value={sidebar.priority ?? null}
                                            onValueChange={(value) =>
                                                value && sidebar.setPriority(value as TicketPriority)
                                            }
                                        >
                                            <SelectTrigger
                                                size="sm"
                                                aria-label="Priority"
                                                disabledReason={sendDisabledReason}
                                                data-attr="ticket-priority-select"
                                            >
                                                <SelectValue placeholder="Select a value" />
                                            </SelectTrigger>
                                            <SelectContent align="end">
                                                {priorityOptions.map((option) => (
                                                    <SelectItem key={option.value} value={option.value}>
                                                        {option.label}
                                                    </SelectItem>
                                                ))}
                                            </SelectContent>
                                        </Select>
                                    </DetailRow>
                                    <DetailRow label="Assignee">
                                        <div className="flex min-w-0 items-center gap-1">
                                            {user?.id != null && !assignedToMe ? (
                                                <Button
                                                    variant="link"
                                                    size="sm"
                                                    onClick={() => sidebar.setAssignee({ type: 'user', id: user.id })}
                                                    disabledReason={sendDisabledReason}
                                                    data-attr="ticket-assign-to-me"
                                                >
                                                    Assign to me
                                                </Button>
                                            ) : null}
                                            <QuillAssigneeSelect
                                                assignee={sidebar.assignee}
                                                onChange={sidebar.setAssignee}
                                                disabledReason={sendDisabledReason}
                                            />
                                        </div>
                                    </DetailRow>
                                    {ticket?.sla_due_at ? (
                                        <DetailRow label="SLA">
                                            <TZLabel
                                                time={ticket.sla_due_at}
                                                className={cn('font-medium', SLA_TONE[getSlaState(ticket.sla_due_at)])}
                                            />
                                        </DetailRow>
                                    ) : null}
                                    <DetailRow label="Snooze">
                                        <QuillTicketSnooze
                                            snoozedUntil={sidebar.snoozedUntil}
                                            onSnooze={sidebar.setSnoozedUntil}
                                            onHold={() => sidebar.setStatus('on_hold')}
                                            disabledReason={sendDisabledReason}
                                        />
                                    </DetailRow>
                                    <div className="flex flex-col gap-1.5 pt-1">
                                        <Text size="xs" variant="muted" render={<dt />}>
                                            Tags
                                        </Text>
                                        <dd className="m-0">
                                            <ObjectTags
                                                tags={sidebar.tags}
                                                {...(sendDisabledReason
                                                    ? { staticOnly: true as const }
                                                    : { onChange: sidebar.setTags, saving: false })}
                                                data-attr="ticket-tags"
                                                wrap
                                            />
                                        </dd>
                                    </div>
                                </dl>
                            </CardContent>
                        </Card>
                        <SupportTicketSidebarWidgets ticketId={ticketId} />
                    </div>
                </div>
                {ticket ? (
                    <QuillDeleteTicketDialog
                        ticketNumber={ticket.ticket_number}
                        open={deleteDialogOpen}
                        onOpenChange={setDeleteDialogOpen}
                        onDelete={sidebar.confirmDeleteTicket}
                        deleting={sidebar.ticketDeleting}
                    />
                ) : null}
            </div>
        </QuillSurfaceContext.Provider>
    )
}
