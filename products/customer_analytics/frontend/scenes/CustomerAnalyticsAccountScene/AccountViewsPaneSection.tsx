import { BindLogic, useValues } from 'kea'
import { Fragment } from 'react'

import { IconDashboard } from '@posthog/icons'
import { Skeleton, Text } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { SidebarRow } from '~/layout/today/sidebar/SidebarRow'
import { SidebarSection } from '~/layout/today/sidebar/SidebarSection'
import { TodayPaneGroupLabel } from '~/layout/today/TodayPaneGroupLabel'

import type { AccountApi, AccountViewApi } from '../../generated/api.schemas'
import { accountDashboardLogic } from './accountDashboardLogic'
import { accountViewsLogic } from './accountViewsLogic'
import { openAccountLogic } from './openAccountLogic'

// The same placeholder rows as the Spaces pane, so a loading section keeps its height.
const SKELETON_ROW_WIDTHS = ['w-3/5', 'w-4/5', 'w-2/5'] as const

interface AccountViewsPaneSectionProps {
    open: boolean
    onToggle: () => void
    searchQuery: string
}

export function AccountViewsPaneSection(props: AccountViewsPaneSectionProps): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    const { openAccount } = useValues(openAccountLogic)
    const { currentTeamId } = useValues(teamLogic)

    if (!featureFlags[FEATURE_FLAGS.CUSTOMER_ANALYTICS_ACCOUNT_DASHBOARDS] || !openAccount || !currentTeamId) {
        return null
    }
    return (
        <BindLogic logic={accountViewsLogic} props={{ projectId: currentTeamId }}>
            <AccountViewsList {...props} account={openAccount.account} requestedTab={openAccount.requestedTab} />
        </BindLogic>
    )
}

function AccountViewsList({
    open,
    onToggle,
    searchQuery,
    account,
    requestedTab,
}: AccountViewsPaneSectionProps & { account: AccountApi; requestedTab: string }): JSX.Element {
    const { views, viewsLoading } = useValues(accountViewsLogic)
    const { engine } = useValues(accountDashboardLogic)
    const query = searchQuery.trim().toLowerCase()
    const matchingViews = views.filter(
        (view) => view.engine === engine && (!query || view.name.toLowerCase().includes(query))
    )
    const groups = [
        { label: 'Your views', views: matchingViews.filter((view) => view.visibility === 'private') },
        { label: 'Team views', views: matchingViews.filter((view) => view.visibility === 'team') },
    ].filter((group) => group.views.length > 0)

    const renderRow = (view: AccountViewApi): JSX.Element => (
        <SidebarRow
            key={view.id}
            value={`account-view:${view.id}`}
            label={view.name}
            icon={<IconDashboard />}
            to={urls.customerAnalyticsAccount(account.id, `view:${view.id}`)}
            active={requestedTab === `view:${view.id}`}
            dataAttr="people-sidebar-account-view"
        />
    )

    return (
        <SidebarSection
            label="Account views"
            open={open}
            onToggle={onToggle}
            divider
            dataAttr="people-section-account-views"
        >
            {viewsLoading && views.length === 0 ? (
                <div role="status" aria-label="Loading views" className="flex flex-col gap-px">
                    {SKELETON_ROW_WIDTHS.map((width) => (
                        <div key={width} aria-hidden className="flex h-7 items-center gap-2 px-2">
                            <Skeleton className="size-3.5 shrink-0 rounded-sm" />
                            <Skeleton className={`h-2.5 ${width}`} />
                        </div>
                    ))}
                </div>
            ) : groups.length === 0 ? (
                <Text size="xs" variant="muted" className="px-2 py-1">
                    {query ? 'No views match your search.' : 'No views for this account yet.'}
                </Text>
            ) : (
                groups.map((group, index) => (
                    <Fragment key={group.label}>
                        <TodayPaneGroupLabel first={index === 0}>{group.label}</TodayPaneGroupLabel>
                        {group.views.map(renderRow)}
                    </Fragment>
                ))
            )}
        </SidebarSection>
    )
}
