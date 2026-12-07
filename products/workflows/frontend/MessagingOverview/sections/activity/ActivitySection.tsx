import { useActions, useMountedLogic, useValues } from 'kea'
import { useMemo } from 'react'

import { IconCursorClick, IconEye, IconLock } from '@posthog/icons'
import { LemonButton, LemonTable, LemonTableColumns, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'

import type { TransactionalEmailLogEntryApi } from 'products/messaging/frontend/generated/api.schemas'
import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import {
    EMAIL_STATUS_DESCRIPTION,
    EMAIL_STATUS_LABEL,
    EMAIL_STATUS_TAG,
    emailReasonText,
} from '../../../Transactional/log/emailLogStatus'
import { PeekLink } from '../../drawer/PeekLink'
import { clickRowLink } from '../../drawer/rowLink'
import { ACTIVITY_PAGE_SIZE } from '../../hubUrl'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'
import { serializeFacetQuery } from '../../search/facetQuery'
import { activityFacetsWithMessages } from '../../search/facets'
import { FacetSearchBar } from '../../search/FacetSearchBar'
import { BuiltInView, SavedViewTabs } from '../../search/SavedViewTabs'
import { activityLogic } from './activityLogic'

const BUILT_IN_VIEWS: (BuiltInView & { query: string })[] = [
    { id: 'all', name: 'All', query: '' },
    { id: 'failed', name: 'Failed', query: 'status:failed' },
    { id: 'bounced', name: 'Bounced', query: 'status:bounced' },
    { id: 'clicked', name: 'Clicked', query: 'clicked:yes' },
]

const COLUMNS: LemonTableColumns<TransactionalEmailLogEntryApi> = [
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
            <span className="ph-no-capture block max-w-[18rem] truncate" title={send.template_name}>
                {send.template_name || <span className="text-secondary">Deleted email</span>}
            </span>
        ),
    },
    {
        title: 'Status',
        key: 'status',
        width: 0,
        render: (_, send) => (
            <Tooltip title={emailReasonText(send.reason) ?? EMAIL_STATUS_DESCRIPTION[send.status]}>
                <LemonTag type={EMAIL_STATUS_TAG[send.status]} className="whitespace-nowrap">
                    {EMAIL_STATUS_LABEL[send.status]}
                </LemonTag>
            </Tooltip>
        ),
    },
    {
        title: 'Engagement',
        key: 'engagement',
        width: 0,
        render: (_, send) =>
            send.opened || send.clicked ? (
                <div className="flex items-center gap-1">
                    {send.opened && (
                        <LemonTag icon={<IconEye />} className="whitespace-nowrap">
                            Opened
                        </LemonTag>
                    )}
                    {send.clicked && (
                        <LemonTag icon={<IconCursorClick />} className="whitespace-nowrap">
                            Clicked
                        </LemonTag>
                    )}
                </div>
            ) : null,
    },
    {
        title: 'Sent',
        key: 'created_at',
        width: 0,
        render: (_, send) => <TZLabel time={send.created_at} className="whitespace-nowrap" />,
    },
]

/** The transactional send log. Workflow and broadcast sends live in each message's own logs. */
export function ActivitySection({ overview }: { overview: MessagingOverviewApi | null }): JSX.Element {
    useMountedLogic(activityLogic)
    const { activity, activityLoading, activityQuery } = useValues(activityLogic)
    const { loadActivity } = useActions(activityLogic)
    const { hub } = useValues(messagingOverviewLogic)
    const { setActivityQuery, setActivityView, setActivityStart } = useActions(messagingOverviewLogic)

    const facets = useMemo(
        () =>
            activityFacetsWithMessages(
                (overview?.filter_options ?? [])
                    .filter((option) => option.kind === 'transactional')
                    .map((option) => ({ value: option.workflow_id, label: option.name }))
            ),
        [overview?.filter_options]
    )
    const filtered = activityQuery.filters.length > 0 || !!activityQuery.text

    return (
        <section className="flex min-w-0 flex-col gap-2" data-attr="messaging-hub-activity">
            <p className="m-0 text-sm text-secondary">
                Transactional email sends from the last 30 days. For workflow and broadcast sends, open any message to
                view its logs.
            </p>
            <FacetSearchBar
                facets={facets}
                query={activityQuery}
                onChange={(query) => setActivityQuery(serializeFacetQuery(query))}
                placeholder="Search by recipient or send ID, or filter by status:, message:, clicked:"
                table="activity"
                data-attr="messaging-hub-activity-search"
            />
            <SavedViewTabs
                table="activity"
                builtIns={BUILT_IN_VIEWS}
                activeViewId={hub.activityView ?? 'all'}
                query={hub.activityQuery}
                onSelect={(viewId, saved) => {
                    if (saved) {
                        setActivityView(saved.id, saved.query)
                        return
                    }
                    const builtIn = BUILT_IN_VIEWS.find((view) => view.id === viewId)
                    setActivityView(viewId === 'all' ? null : viewId, builtIn?.query ?? '')
                }}
            />
            {activity?.status === 'forbidden' ? (
                <div
                    className="flex flex-col items-center gap-2 rounded-lg border bg-surface-primary px-4 py-10 text-center"
                    data-attr="messaging-hub-activity-forbidden"
                >
                    <IconLock className="text-2xl text-secondary" />
                    <span className="font-semibold">You need access to people to see who was emailed</span>
                    <span className="max-w-md text-sm text-secondary">
                        Each send shows its recipient, so the send log needs view access to people in this project. Ask
                        a project admin for access.
                    </span>
                </div>
            ) : activity?.status === 'error' ? (
                <div
                    className="flex flex-col items-center gap-2 rounded-lg border bg-surface-primary px-4 py-10 text-center"
                    data-attr="messaging-hub-activity-error"
                >
                    <span className="font-semibold">Couldn't load the send log</span>
                    <LemonButton type="secondary" size="small" onClick={loadActivity}>
                        Try again
                    </LemonButton>
                </div>
            ) : (
                <LemonTable<TransactionalEmailLogEntryApi>
                    data-attr="messaging-hub-activity-table"
                    dataSource={activity?.status === 'ready' ? activity.rows : []}
                    columns={COLUMNS}
                    rowKey="message_id"
                    loading={activityLoading}
                    rowClassName="cursor-pointer"
                    onRow={() => ({ onClick: clickRowLink, onAuxClick: clickRowLink })}
                    pagination={{
                        controlled: true,
                        pageSize: ACTIVITY_PAGE_SIZE,
                        currentPage: Math.floor(hub.activityStart / ACTIVITY_PAGE_SIZE) + 1,
                        entryCount:
                            hub.activityStart +
                            (activity?.status === 'ready' ? activity.rows.length + (activity.hasMore ? 1 : 0) : 0),
                        entryCountIsLowerBound: activity?.status === 'ready' && activity.hasMore,
                        onBackward:
                            hub.activityStart > 0
                                ? () => setActivityStart(hub.activityStart - ACTIVITY_PAGE_SIZE)
                                : undefined,
                        onForward:
                            activity?.status === 'ready' && activity.hasMore
                                ? () => setActivityStart(hub.activityStart + ACTIVITY_PAGE_SIZE)
                                : undefined,
                    }}
                    emptyState={
                        filtered ? 'No sends match these filters.' : 'No transactional email sends in the last 30 days.'
                    }
                />
            )}
        </section>
    )
}
