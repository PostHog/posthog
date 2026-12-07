import { useActions, useValues } from 'kea'

import { IconLock } from '@posthog/icons'
import { LemonButton, LemonInput, LemonTable, LemonTableColumns, LemonTag } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { Lettermark } from 'lib/lemon-ui/Lettermark'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { TransactionalEmailLogEntryApi } from 'products/messaging/frontend/generated/api.schemas'

import { EMAIL_STATUS_LABEL, EMAIL_STATUS_TAG } from '../../../Transactional/log/emailLogStatus'
import { PeekLink } from '../../drawer/PeekLink'
import { RECIPIENTS_PAGE_SIZE, Recipient, emailLocalPart, recipientsLogic } from './recipientsLogic'

function RecipientStatusTags({ recipient }: { recipient: Recipient }): JSX.Element {
    const { status, email } = recipient
    if (!email) {
        return <span className="text-xs text-tertiary">No email address</span>
    }
    const tags: JSX.Element[] = []
    if (status.suppressed) {
        tags.push(
            <LemonTag key="suppressed" type="danger">
                Suppressed
            </LemonTag>
        )
    }
    if (status.optedOutOfAll) {
        tags.push(
            <LemonTag key="all" type="warning">
                Opted out of all
            </LemonTag>
        )
    } else if (status.optedOutTopics) {
        tags.push(
            <LemonTag key="topics" type="warning">
                {status.optedOutTopics === 1 ? 'Opted out of 1 topic' : `Opted out of ${status.optedOutTopics} topics`}
            </LemonTag>
        )
    }
    if (tags.length) {
        return <div className="flex flex-wrap gap-1">{tags}</div>
    }
    if (status.suppressed === null || status.optedOutOfAll === null) {
        return <span className="text-xs text-tertiary">Status unavailable</span>
    }
    return <LemonTag type="success">Reachable by email</LemonTag>
}

const COLUMNS: LemonTableColumns<Recipient> = [
    {
        title: 'Person',
        key: 'person',
        render: (_, recipient) => {
            const label = recipient.email ? emailLocalPart(recipient.email) : recipient.name
            return (
                <Link
                    to={urls.personByUUID(recipient.personId)}
                    className="flex min-w-0 items-center gap-2 text-primary hover:underline"
                    data-attr="messaging-hub-recipient-person"
                >
                    <Lettermark name={label} index={recipient.personId} rounded size="small" />
                    <span className="ph-no-capture flex min-w-0 flex-col leading-tight">
                        <span className="max-w-[18rem] truncate font-semibold">{recipient.name}</span>
                        {recipient.email && recipient.email !== recipient.name && (
                            <span className="max-w-[18rem] truncate text-xs text-secondary">{recipient.email}</span>
                        )}
                    </span>
                </Link>
            )
        },
    },
    {
        title: 'Email status',
        key: 'status',
        tooltip: 'Whether the person opted out of messages or is on the suppression list.',
        render: (_, recipient) => <RecipientStatusTags recipient={recipient} />,
    },
    {
        title: 'Last seen',
        key: 'last_seen_at',
        width: 0,
        render: (_, recipient) =>
            recipient.lastSeenAt ? (
                <TZLabel time={recipient.lastSeenAt} className="whitespace-nowrap" />
            ) : (
                <span className="text-tertiary">-</span>
            ),
    },
]

const SEND_COLUMNS: LemonTableColumns<TransactionalEmailLogEntryApi> = [
    {
        title: 'Recipient',
        key: 'recipient',
        render: (_, send) => (
            <PeekLink
                target={{ kind: 'send', id: send.message_id }}
                title={send.template_name || null}
                className="ph-no-capture block max-w-[20rem] truncate font-semibold text-primary hover:underline"
            >
                {send.recipient}
            </PeekLink>
        ),
    },
    {
        title: 'Message',
        key: 'template',
        render: (_, send) => (
            <span className="ph-no-capture block max-w-[18rem] truncate">{send.template_name || 'Deleted email'}</span>
        ),
    },
    {
        title: 'Status',
        key: 'status',
        width: 0,
        render: (_, send) => (
            <LemonTag type={EMAIL_STATUS_TAG[send.status]}>{EMAIL_STATUS_LABEL[send.status]}</LemonTag>
        ),
    },
    {
        title: 'Sent',
        key: 'created_at',
        width: 0,
        render: (_, send) => <TZLabel time={send.created_at} className="whitespace-nowrap" />,
    },
]

function SendLookup(): JSX.Element | null {
    const { search, sendLookup, sendLookupLoading } = useValues(recipientsLogic)
    if (!search.trim()) {
        return null
    }
    return (
        <div className="flex flex-col gap-2" data-attr="messaging-hub-recipient-sends">
            <h3 className="m-0 text-sm font-semibold">Recent transactional sends matching this search</h3>
            {sendLookup?.status === 'forbidden' ? (
                <span className="text-sm text-secondary">You need access to people to see who was emailed.</span>
            ) : sendLookup?.status === 'error' ? (
                <span className="text-sm text-secondary">Couldn't search the send log.</span>
            ) : (
                <LemonTable<TransactionalEmailLogEntryApi>
                    size="small"
                    dataSource={sendLookup?.status === 'ready' ? sendLookup.sends : []}
                    columns={SEND_COLUMNS}
                    rowKey="message_id"
                    loading={sendLookupLoading}
                    emptyState="No transactional sends in the last 30 days match this search."
                />
            )}
        </div>
    )
}

export function RecipientsTab(): JSX.Element {
    const { search, offset, recipients, recipientsLoading } = useValues(recipientsLogic)
    const { setSearch, setOffset, loadRecipients } = useActions(recipientsLogic)

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-hub-recipients">
            <LemonInput
                type="search"
                className="ph-no-capture max-w-md"
                placeholder="Search people by name, email or distinct ID"
                value={search}
                onChange={setSearch}
                data-attr="messaging-hub-recipients-search"
            />
            {recipients?.status === 'forbidden' ? (
                <div className="flex flex-col items-center gap-2 rounded-lg border bg-surface-primary px-4 py-10 text-center">
                    <IconLock className="text-2xl text-secondary" />
                    <span className="font-semibold">You need access to people to see recipients</span>
                    <span className="max-w-md text-sm text-secondary">
                        Ask a project admin for view access to people.
                    </span>
                </div>
            ) : recipients?.status === 'error' ? (
                <div className="flex flex-col items-center gap-2 rounded-lg border bg-surface-primary px-4 py-10 text-center">
                    <span className="font-semibold">Couldn't load people</span>
                    <LemonButton type="secondary" size="small" onClick={loadRecipients}>
                        Try again
                    </LemonButton>
                </div>
            ) : (
                <LemonTable<Recipient>
                    data-attr="messaging-hub-recipients-table"
                    dataSource={recipients?.status === 'ready' ? recipients.recipients : []}
                    columns={COLUMNS}
                    rowKey="personId"
                    loading={recipientsLoading}
                    pagination={{
                        controlled: true,
                        pageSize: RECIPIENTS_PAGE_SIZE,
                        currentPage: Math.floor(offset / RECIPIENTS_PAGE_SIZE) + 1,
                        entryCount:
                            recipients?.status === 'ready'
                                ? (recipients.count ??
                                  offset + recipients.recipients.length + (recipients.hasMore ? 1 : 0))
                                : 0,
                        entryCountIsLowerBound: recipients?.status === 'ready' && recipients.count === null,
                        onBackward: offset > 0 ? () => setOffset(offset - RECIPIENTS_PAGE_SIZE) : undefined,
                        onForward:
                            recipients?.status === 'ready' && recipients.hasMore
                                ? () => setOffset(offset + RECIPIENTS_PAGE_SIZE)
                                : undefined,
                    }}
                    emptyState={search.trim() ? 'No people match this search.' : 'No people in this project yet.'}
                />
            )}
            <SendLookup />
        </div>
    )
}
