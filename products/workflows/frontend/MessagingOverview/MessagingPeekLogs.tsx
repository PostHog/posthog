import { useActions, useValues } from 'kea'

import { IconLock, IconWarning } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSkeleton, LemonTable, LemonTag, LemonTagType } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'

import type { EmailDeliveryStatusEnumApi } from 'products/messaging/frontend/generated/api.schemas'

import { PEEK_LOGS_PAGE_SIZE, PEEK_LOG_RETENTION_DAYS, PeekLogRow, messagingPeekLogic } from './messagingPeekLogic'

const STATUS_TAGS: Record<EmailDeliveryStatusEnumApi, LemonTagType> = {
    queued: 'muted',
    sent: 'default',
    delivered: 'success',
    bounced: 'danger',
    complained: 'danger',
    failed: 'danger',
}

function LogsNotice({ icon, title, body }: { icon: JSX.Element; title: string; body: string }): JSX.Element {
    return (
        <div
            className="flex flex-col items-center gap-1 py-10 text-center"
            data-attr="messaging-overview-peek-logs-notice"
        >
            <span className="text-2xl text-tertiary">{icon}</span>
            <h4 className="m-0 text-sm font-semibold">{title}</h4>
            <p className="m-0 max-w-md text-sm text-secondary">{body}</p>
        </div>
    )
}

export function MessagingPeekLogs(): JSX.Element {
    const { logs, logsLoading, logsPage, message } = useValues(messagingPeekLogic)
    const { setLogsPage, loadLogs } = useActions(messagingPeekLogic)

    if (!logs) {
        return <LemonSkeleton className="h-40" />
    }
    if (logs.state === 'push') {
        return (
            <LogsNotice
                icon={<IconWarning />}
                title="No send log for push"
                body="Push notifications have no per-recipient log. The Overview tab shows how many were sent and opened."
            />
        )
    }
    if (logs.state === 'unavailable') {
        return (
            <LogsNotice
                icon={<IconWarning />}
                title="Sent emails aren't listed here yet"
                body="This project can't list a workflow's sent emails here yet. Open the message in its editor to see its logs."
            />
        )
    }
    if (logs.state === 'denied') {
        return (
            <LogsNotice
                icon={<IconLock />}
                title="You can't see this message's sends"
                body="Viewing sent emails needs access to this workflow. Ask a project admin for access."
            />
        )
    }
    if (logs.state === 'error') {
        return (
            <LemonBanner
                type="error"
                action={{
                    children: 'Try again',
                    onClick: () => loadLogs(),
                    'data-attr': 'messaging-overview-peek-logs-retry',
                }}
            >
                Couldn't load the sent emails. Try again, and if it keeps happening contact support.
            </LemonBanner>
        )
    }

    return (
        <div className="flex flex-col gap-2" data-attr="messaging-overview-peek-logs">
            <p className="m-0 text-xs text-secondary">
                {`Emails sent in the last ${PEEK_LOG_RETENTION_DAYS} days, newest first. Older sends are no longer kept.`}
            </p>
            {!logs.engagementEnabled && (
                <LemonBanner type="info">
                    Engagement events are off for this project, so some sends show no subject, delivery, opens or
                    clicks.
                </LemonBanner>
            )}
            <LemonTable<PeekLogRow>
                dataSource={logs.rows}
                rowKey="id"
                loading={logsLoading}
                emptyState={`No emails sent in the last ${PEEK_LOG_RETENTION_DAYS} days.`}
                columns={[
                    {
                        title: 'Recipient',
                        key: 'recipient',
                        render: (_, row) => <span className="ph-no-capture">{row.recipient}</span>,
                    },
                    {
                        title: message?.is_code_send ? 'Template' : 'Subject',
                        key: 'subject',
                        render: (_, row) => <span className="ph-no-capture text-secondary">{row.subject || '-'}</span>,
                    },
                    {
                        title: 'Status',
                        key: 'status',
                        render: (_, row) => (
                            <div className="flex flex-wrap gap-1">
                                <LemonTag size="small" type={STATUS_TAGS[row.status]}>
                                    {row.status}
                                </LemonTag>
                                {row.opened && <LemonTag size="small">Opened</LemonTag>}
                                {row.clicked && <LemonTag size="small">Clicked</LemonTag>}
                            </div>
                        ),
                    },
                    { title: 'Sent', key: 'at', render: (_, row) => <TZLabel time={row.at} /> },
                ]}
            />
            {(logsPage > 1 || logs.hasMore) && (
                <div className="flex justify-end gap-2">
                    <LemonButton
                        size="small"
                        type="secondary"
                        disabledReason={
                            logsLoading ? 'Loading sends' : logsPage === 1 ? 'This is the first page' : undefined
                        }
                        onClick={() => setLogsPage(logsPage - 1)}
                        data-attr="messaging-overview-peek-logs-previous"
                    >
                        Newer
                    </LemonButton>
                    <LemonButton
                        size="small"
                        type="secondary"
                        disabledReason={logsLoading ? 'Loading sends' : logs.hasMore ? undefined : 'No older sends'}
                        onClick={() => setLogsPage(logsPage + 1)}
                        data-attr="messaging-overview-peek-logs-next"
                    >
                        {`Older ${PEEK_LOGS_PAGE_SIZE}`}
                    </LemonButton>
                </div>
            )}
        </div>
    )
}
