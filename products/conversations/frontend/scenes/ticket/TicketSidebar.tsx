import { useActions, useValues } from 'kea'

import { IconChevronDown, IconEllipsis, IconTrash } from '@posthog/icons'
import { LemonButton, LemonCard, LemonMenu, LemonSelect, LemonTag, Link, Spinner } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonCalendarSelectInput } from 'lib/lemon-ui/LemonCalendar/LemonCalendarSelect'
import { cn } from 'lib/utils/css-classes'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { PersonDisplay } from 'products/persons/frontend/components/PersonDisplay'

import { AssigneeIconDisplay, AssigneeLabelDisplay, AssigneeSelect } from '../../components/Assignee'
import { ChannelsTag, getChannelThreadUrl } from '../../components/Channels/ChannelsTag'
import { IdentityBadge } from '../../components/IdentityBadge/IdentityBadge'
import { SlaDisplay } from '../../components/SlaDisplay/SlaDisplay'
import { SupportTicketSidebarWidgets } from '../../components/SupportTicketSidebarWidgets/SupportTicketSidebarWidgets'
import { TicketTags } from '../../components/TicketTags'
import { type TicketPriority, type TicketStatus, priorityOptions, statusOptionsWithoutAll } from '../../types'
import { QuillTicketSidebar } from './QuillTicketSidebar'
import { supportTicketSceneLogic } from './supportTicketSceneLogic'
import { personDistinctIdForTicket, ticketPerson } from './ticketPerson'

export interface TicketSidebarProps {
    ticketId: string
    /** Why the agent can't change the ticket, such as missing edit access */
    sendDisabledReason?: string
    className?: string
}

/** The ticket's customer, its details and settings, then the widgets. Under `today-rail-nav` it renders the quill sidebar. */
export function TicketSidebar({ ticketId, sendDisabledReason, className }: TicketSidebarProps): JSX.Element {
    const logic = supportTicketSceneLogic({ id: ticketId })
    const {
        ticket,
        status,
        priority,
        assignee,
        tags,
        snoozedUntil,
        ticketUpdating,
        ticketDeleting,
        deleteDisabledReason,
    } = useValues(logic)
    const { setStatus, setPriority, setAssignee, setTags, setSnoozedUntil, deleteTicket } = useActions(logic)
    const { user } = useValues(userLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillTicketSidebar ticketId={ticketId} sendDisabledReason={sendDisabledReason} className={className} />
    }

    return (
        <div
            className={cn(
                'space-y-4 flex-1 min-w-[300px] @min-[48rem]/main-content:h-full @min-[48rem]/main-content:min-h-0 @min-[48rem]/main-content:overflow-y-auto',
                className
            )}
        >
            <LemonCard hoverEffect={false} className="p-3">
                {/* Customer */}
                {ticket?.distinct_id && (
                    <>
                        <div className="flex items-center justify-between mb-3">
                            <h3 className="text-sm font-semibold">Customer</h3>
                            <LemonButton
                                size="small"
                                type="secondary"
                                onClick={(e) => {
                                    e.stopPropagation()
                                    newInternalTab(urls.personByDistinctId(personDistinctIdForTicket(ticket)))
                                }}
                            >
                                View person
                            </LemonButton>
                        </div>
                        <div className="flex items-center flex-wrap gap-2">
                            <PersonDisplay
                                person={ticketPerson(ticket)}
                                withIcon
                                withCopyEmailButton
                                withComposeTicketButton
                            />
                            <IdentityBadge verified={ticket.identity_verified} />
                        </div>
                        <div className="my-3 border-t" />
                    </>
                )}

                {/* Ticket info */}
                <div className="flex items-center justify-between gap-2 mb-2">
                    <div className="flex items-center gap-1">
                        <h3 className="text-sm font-semibold">Ticket info</h3>
                        {ticketUpdating && <Spinner className="text-muted-alt" />}
                    </div>
                    <LemonMenu
                        items={[
                            {
                                label: 'Delete ticket',
                                icon: <IconTrash />,
                                status: 'danger',
                                onClick: () => deleteTicket(),
                                disabledReason:
                                    deleteDisabledReason ?? (ticketDeleting ? 'Deleting ticket…' : undefined),
                                'data-attr': 'ticket-delete',
                            },
                        ]}
                        placement="bottom-end"
                    >
                        <LemonButton
                            size="xsmall"
                            icon={<IconEllipsis />}
                            tooltip="More ticket actions"
                            aria-label="More ticket actions"
                            data-attr="ticket-more-menu"
                        />
                    </LemonMenu>
                </div>
                <div className="space-y-2 text-xs">
                    {ticket?.created_at && (
                        <div className="flex justify-between">
                            <span className="text-muted-alt">Created</span>
                            <span>
                                <TZLabel time={ticket.created_at} />
                            </span>
                        </div>
                    )}
                    {ticket?.updated_at && (
                        <div className="flex justify-between">
                            <span className="text-muted-alt">Updated</span>
                            <span>
                                <TZLabel time={ticket.updated_at} />
                            </span>
                        </div>
                    )}
                    {ticket?.channel_source && (
                        <div className="flex justify-between">
                            <span className="text-muted-alt">Channel</span>
                            <span className="capitalize">
                                <ChannelsTag
                                    channel={ticket.channel_source}
                                    detail={ticket.channel_detail}
                                    to={getChannelThreadUrl(ticket)}
                                />
                            </span>
                        </div>
                    )}
                    {ticket?.channel_source === 'email' && ticket?.email_subject && (
                        <div className="flex justify-between items-start gap-2">
                            <span className="text-muted-alt shrink-0">Subject</span>
                            <span className="text-xs truncate text-right" title={ticket.email_subject}>
                                {ticket.email_subject}
                            </span>
                        </div>
                    )}
                    {ticket?.channel_source === 'email' && ticket?.email_from && (
                        <div className="flex justify-between items-start gap-2">
                            <span className="text-muted-alt shrink-0">From</span>
                            <span className="text-xs truncate text-right" title={ticket.email_from}>
                                {ticket.email_from}
                            </span>
                        </div>
                    )}
                    {ticket?.channel_source === 'email' && ticket?.email_to && (
                        <div className="flex justify-between items-start gap-2">
                            <span className="text-muted-alt shrink-0">To</span>
                            <span className="text-xs truncate text-right" title={ticket.email_to}>
                                {ticket.email_to}
                            </span>
                        </div>
                    )}
                    {ticket?.channel_source === 'email' &&
                        ticket?.cc_participants &&
                        ticket.cc_participants.length > 0 && (
                            <div className="flex justify-between items-start gap-2">
                                <span className="text-muted-alt shrink-0">CC</span>
                                <span className="text-xs truncate text-right" title={ticket.cc_participants.join(', ')}>
                                    {ticket.cc_participants.join(', ')}
                                </span>
                            </div>
                        )}
                    {ticket?.channel_source === 'email' && ticket?.email_to && (
                        <div className="flex justify-between items-start gap-2">
                            <span className="text-muted-alt shrink-0">To</span>
                            <span className="text-xs truncate text-right" title={ticket.email_to}>
                                {ticket.email_to}
                            </span>
                        </div>
                    )}
                    {ticket?.channel_source === 'github' && ticket?.github_repo && ticket?.github_issue_number && (
                        <div className="flex justify-between items-center">
                            <span className="text-muted-alt">GitHub issue</span>
                            <Link
                                to={`https://github.com/${ticket.github_repo}/issues/${ticket.github_issue_number}`}
                                target="_blank"
                                className="text-xs"
                            >
                                <LemonTag type="highlight">
                                    {ticket.github_repo}#{ticket.github_issue_number}
                                </LemonTag>
                            </Link>
                        </div>
                    )}
                    {ticket?.zendesk_ticket_id && (
                        <div className="flex justify-between items-center">
                            <span className="text-muted-alt">Zendesk ID</span>
                            <LemonTag type="highlight">#{ticket.zendesk_ticket_id}</LemonTag>
                        </div>
                    )}
                    {ticket?.intercom_conversation_id && (
                        <div className="flex justify-between items-center">
                            <span className="text-muted-alt">Intercom ID</span>
                            <LemonTag type="highlight">#{ticket.intercom_conversation_id}</LemonTag>
                        </div>
                    )}
                    {ticket?.pylon_issue_id && (
                        <div className="flex justify-between items-center gap-2">
                            <span className="text-muted-alt shrink-0">Pylon ID</span>
                            <LemonTag type="highlight" className="truncate" title={ticket.pylon_issue_id}>
                                {ticket.pylon_issue_id}
                            </LemonTag>
                        </div>
                    )}
                    {ticket?.session_context?.current_url && (
                        <div className="flex justify-between items-start gap-2">
                            <span className="text-muted-alt shrink-0">Page URL</span>
                            <Link
                                to={ticket.session_context.current_url}
                                target="_blank"
                                className="text-xs truncate text-right"
                                title={ticket.session_context.current_url}
                            >
                                {ticket.session_context.current_url}
                            </Link>
                        </div>
                    )}
                    <div className="flex justify-between items-center">
                        <span className="text-muted-alt">Status</span>
                        <LemonSelect
                            size="small"
                            value={status}
                            options={statusOptionsWithoutAll}
                            onChange={(value: TicketStatus | null) => value && setStatus(value)}
                            dropdownMatchSelectWidth={false}
                            disabledReason={sendDisabledReason}
                        />
                    </div>
                    <div className="flex justify-between items-center">
                        <span className="text-muted-alt">Priority</span>
                        <LemonSelect
                            size="small"
                            value={priority}
                            options={priorityOptions}
                            onChange={(value: TicketPriority | null) => value && setPriority(value)}
                            dropdownMatchSelectWidth={false}
                            disabledReason={sendDisabledReason}
                        />
                    </div>
                    <div className="flex justify-between items-start">
                        <span className="text-muted-alt">Assignee</span>
                        <div className="flex flex-col items-end gap-1">
                            {user?.id != null &&
                                !(assignee?.type === 'user' && String(assignee.id) === String(user.id)) && (
                                    <LemonButton
                                        size="xxsmall"
                                        type="tertiary"
                                        onClick={() => setAssignee({ type: 'user', id: user.id })}
                                        disabledReason={sendDisabledReason}
                                    >
                                        <span className="text-accent">Assign to me</span>
                                    </LemonButton>
                                )}
                            <AssigneeSelect
                                assignee={assignee}
                                onChange={setAssignee}
                                disabledReason={sendDisabledReason}
                            >
                                {(resolvedAssignee, isOpen) => (
                                    <LemonButton
                                        size="small"
                                        type="secondary"
                                        active={isOpen}
                                        sideIcon={<IconChevronDown />}
                                        disabledReason={sendDisabledReason}
                                    >
                                        <span className="flex items-center gap-1">
                                            <AssigneeIconDisplay assignee={resolvedAssignee} size="small" />
                                            <AssigneeLabelDisplay assignee={resolvedAssignee} size="small" />
                                        </span>
                                    </LemonButton>
                                )}
                            </AssigneeSelect>
                        </div>
                    </div>
                    {ticket?.sla_due_at && (
                        <div className="flex justify-between items-center">
                            <span className="text-muted-alt">SLA</span>
                            <SlaDisplay slaDueAt={ticket.sla_due_at} />
                        </div>
                    )}
                    <div className="flex justify-between items-center">
                        <span className="text-muted-alt">Snooze</span>
                        <LemonCalendarSelectInput
                            value={snoozedUntil ? dayjs(snoozedUntil) : null}
                            onChange={(date) => setSnoozedUntil(date ? date.startOf('minute').toISOString() : null)}
                            granularity="minute"
                            selectionPeriod="upcoming"
                            clearable
                            placeholder="Not snoozed"
                            applyActions={[
                                {
                                    label: 'Apply and set to on hold',
                                    onClick: (date) => {
                                        setSnoozedUntil(date.startOf('minute').toISOString())
                                        setStatus('on_hold')
                                    },
                                },
                            ]}
                            buttonProps={{
                                size: 'small',
                                type: 'secondary',
                                fullWidth: false,
                                disabledReason: sendDisabledReason,
                            }}
                        />
                    </div>
                    <div className="flex justify-between items-start gap-2">
                        <span className="text-muted-alt shrink-0">Tags</span>
                        <TicketTags tags={tags} onChange={setTags} saving={false} disabledReason={sendDisabledReason} />
                    </div>
                </div>
            </LemonCard>

            <SupportTicketSidebarWidgets ticketId={ticketId} />
        </div>
    )
}
