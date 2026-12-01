import { useActions, useValues } from 'kea'
import { combineUrl, router } from 'kea-router'

import { prettifyScoutSkillName } from '@posthog/agent-contracts/scout-names'
import { IconRefresh } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTable, Link } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import type { AccountScoutReportApi } from 'products/customer_analytics/frontend/generated/api.schemas'

import { AccountViewTileHeaderActions } from '../../scenes/CustomerAnalyticsAccountScene/AccountViewTileHeaderActions'
import { AccountScoutReportsProps, accountScoutReportsLogic } from './accountScoutReportsLogic'

export function AccountScoutReports(props: AccountScoutReportsProps): JSX.Element {
    const logic = accountScoutReportsLogic(props)
    const { reportsState, reportsStateLoading } = useValues(logic)
    const { loadReports, refreshReports, reportOpened } = useActions(logic)
    const { location } = useValues(router)
    const { page, error } = reportsState
    const back = removeProjectIdIfPresent(location.pathname) + location.search + location.hash

    if (error === 'denied') {
        return <LemonBanner type="info">You need access to the account and the Inbox to see Scout reports.</LemonBanner>
    }

    return (
        <div className="flex flex-col gap-2">
            <AccountViewTileHeaderActions>
                <LemonButton
                    type="tertiary"
                    size="small"
                    icon={<IconRefresh />}
                    tooltip="Refresh Scout reports"
                    aria-label="Refresh Scout reports"
                    loading={reportsStateLoading}
                    onClick={refreshReports}
                />
            </AccountViewTileHeaderActions>
            {(page || !error) && (
                <LemonTable<AccountScoutReportApi>
                    size="small"
                    embedded={props.embedded}
                    rowKey="id"
                    dataSource={page?.results ?? []}
                    loading={!page && !error}
                    emptyState={
                        page?.next
                            ? 'No Scout reports found yet. Load more to check older reports.'
                            : 'No Scout reports are linked to this account.'
                    }
                    columns={[
                        {
                            title: 'Report',
                            render: (_, report) => (
                                <div className="flex min-w-0 flex-col">
                                    <Link
                                        to={combineUrl(urls.inboxReport('reports', report.id), { back }).url}
                                        onClick={reportOpened}
                                    >
                                        {report.title || 'Untitled report'}
                                    </Link>
                                    {report.scout_name && (
                                        <span className="text-secondary text-xs">
                                            {prettifyScoutSkillName(report.scout_name)}
                                        </span>
                                    )}
                                </div>
                            ),
                        },
                        {
                            title: 'Published',
                            width: 0,
                            render: (_, report) => <TZLabel time={report.created_at} />,
                        },
                    ]}
                />
            )}
            {error === 'request' ? (
                <LemonBanner
                    type="error"
                    action={{ children: 'Retry', loading: reportsStateLoading, onClick: () => loadReports(!!page) }}
                >
                    Could not load Scout reports.
                </LemonBanner>
            ) : (
                page?.next && (
                    <LemonButton size="small" loading={reportsStateLoading} onClick={() => loadReports(true)}>
                        Load more
                    </LemonButton>
                )
            )}
        </div>
    )
}
