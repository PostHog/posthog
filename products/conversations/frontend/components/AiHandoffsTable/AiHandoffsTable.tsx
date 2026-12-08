import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { LemonBanner, LemonTable, LemonTableColumns, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { stripMarkdown } from 'lib/utils/markdown'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { urls } from 'scenes/urls'

import { PersonDisplay } from 'products/persons/frontend/components/PersonDisplay'

import { AiHandoffReasonEnumApi } from '../../generated/api.schemas'
import { aiHandoffReasonDescription, aiHandoffReasonLabel } from '../../scenes/aiHandoffs/aiHandoffReasons'
import {
    AI_HANDOFFS_PAGE_SIZE,
    type AiHandoffTicket,
    aiHandoffsSceneLogic,
} from '../../scenes/aiHandoffs/aiHandoffsSceneLogic'
import { AiHandoffsEmptyState } from '../AiHandoffsEmptyState/AiHandoffsEmptyState'
import { AssigneeDisplay, AssigneeResolver } from '../Assignee'
import { ChannelsTag, getChannelThreadUrl } from '../Channels/ChannelsTag'

const REASON_TAG_TYPE: Record<AiHandoffReasonEnumApi, 'success' | 'highlight' | 'warning'> = {
    [AiHandoffReasonEnumApi.ReplyReady]: 'success',
    [AiHandoffReasonEnumApi.QuestionReady]: 'highlight',
    [AiHandoffReasonEnumApi.NeedsAnswer]: 'warning',
}

const COLUMNS: LemonTableColumns<AiHandoffTicket> = [
    {
        title: 'Ticket',
        key: 'ticket_number',
        width: 80,
        render: (_, ticket) => <span className="text-xs font-mono text-muted-alt">{ticket.ticket_number}</span>,
    },
    {
        title: 'Person',
        key: 'customer',
        render: (_, ticket) => (
            <PersonDisplay
                person={
                    ticket.person
                        ? {
                              id: ticket.person.id,
                              distinct_id: ticket.distinct_id,
                              distinct_ids: ticket.person.distinct_ids,
                              properties: { ...ticket.anonymous_traits, ...ticket.person.properties },
                          }
                        : { distinct_id: ticket.distinct_id, properties: ticket.anonymous_traits || {} }
                }
                withIcon
            />
        ),
    },
    {
        title: 'Customer wrote',
        key: 'last_message',
        render: (_, ticket) =>
            ticket.last_message_text ? (
                <span className="ph-no-capture line-clamp-2 max-w-md text-xs">
                    {stripMarkdown(ticket.last_message_text)}
                </span>
            ) : (
                <span className="text-muted-alt text-xs">—</span>
            ),
    },
    {
        title: 'AI agent',
        key: 'ai_handoff',
        render: (_, ticket) => (
            <div className="flex max-w-md flex-col items-start gap-1">
                {ticket.ai_handoff_reason && (
                    <Tooltip title={aiHandoffReasonDescription[ticket.ai_handoff_reason]}>
                        <LemonTag type={REASON_TAG_TYPE[ticket.ai_handoff_reason]}>
                            {aiHandoffReasonLabel[ticket.ai_handoff_reason]}
                        </LemonTag>
                    </Tooltip>
                )}
                {ticket.ai_note_preview && (
                    <span className="ph-no-capture line-clamp-2 text-xs text-secondary">
                        {stripMarkdown(ticket.ai_note_preview)}
                    </span>
                )}
            </div>
        ),
    },
    {
        title: 'Assignee',
        key: 'assignee',
        render: (_, ticket) => (
            <AssigneeResolver assignee={ticket.assignee ?? null}>
                {({ assignee }) => <AssigneeDisplay assignee={assignee} size="small" />}
            </AssigneeResolver>
        ),
    },
    {
        title: 'Channel',
        key: 'channel',
        render: (_, ticket) => (
            <ChannelsTag
                channel={ticket.channel_source}
                detail={ticket.channel_detail}
                to={getChannelThreadUrl(ticket)}
                emailTo={ticket.email_to}
            />
        ),
    },
    {
        title: 'Updated',
        key: 'updated_at',
        render: (_, ticket) => <TZLabel time={ticket.updated_at} className="text-xs text-muted-alt" />,
    },
]

export function AiHandoffsTable(): JSX.Element {
    const { page, pageLoading, pageLoadFailed, currentPage, counts, hasActiveFilters } = useValues(aiHandoffsSceneLogic)
    const { setCurrentPage, resetFilters, reportHandoffOpened, loadPage } = useActions(aiHandoffsSceneLogic)
    const { push } = useActions(router)

    const totalCount = page?.count ?? 0

    if (pageLoadFailed && page === null) {
        return (
            <LemonBanner
                type="error"
                action={{ children: 'Try again', onClick: () => loadPage(), 'data-attr': 'ai-handoffs-retry' }}
            >
                Could not load AI handoffs.
            </LemonBanner>
        )
    }

    return (
        <LemonTable<AiHandoffTicket>
            dataSource={page?.results ?? []}
            rowKey="id"
            columns={COLUMNS}
            // `page` is null until the first response, so the empty state cannot show before it.
            loading={pageLoading || page === null}
            disableTableWhileLoading={false}
            emptyState={
                <AiHandoffsEmptyState
                    inProgress={counts?.in_progress ?? 0}
                    hasActiveFilters={hasActiveFilters}
                    onClearFilters={resetFilters}
                />
            }
            pagination={{
                controlled: true,
                currentPage,
                pageSize: AI_HANDOFFS_PAGE_SIZE,
                entryCount: totalCount,
                onBackward: currentPage > 1 ? () => setCurrentPage(currentPage - 1) : undefined,
                onForward:
                    currentPage * AI_HANDOFFS_PAGE_SIZE < totalCount
                        ? () => setCurrentPage(currentPage + 1)
                        : undefined,
            }}
            onRow={(ticket) => {
                const ticketUrl = urls.supportTicketDetail(ticket.ticket_number)
                const openInNewTab = (event: React.MouseEvent): void => {
                    event.preventDefault()
                    event.stopPropagation()
                    reportHandoffOpened(ticket)
                    newInternalTab(ticketUrl)
                }
                return {
                    'data-attr': 'ai-handoffs-row',
                    onClick: (event: React.MouseEvent) => {
                        if (event.metaKey || event.ctrlKey) {
                            openInNewTab(event)
                        } else {
                            reportHandoffOpened(ticket)
                            push(ticketUrl)
                        }
                    },
                    onAuxClick: (event: React.MouseEvent) => {
                        if (event.button === 1) {
                            openInNewTab(event)
                        }
                    },
                }
            }}
        />
    )
}
