import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconDashboard, IconPlus } from '@posthog/icons'
import {
    Button,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    IconStack,
    IconStackItem,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    Skeleton,
} from '@posthog/quill'

import { AccountDashboard } from './AccountDashboard'
import { accountViewsLogic } from './accountViewsLogic'
import { customerAnalyticsAccountSceneLogic } from './customerAnalyticsAccountSceneLogic'
import { newAccountViewDialogLogic } from './newAccountViewDialogLogic'

const VIEW_TAB_PREFIX = 'view:'

interface AccountDashboardAreaProps {
    projectId: number
    accountId: string
    requestedTab: string
}

/** The dashboards v2 view the URL names, or a prompt to pick or create one. */
export function AccountDashboardArea({ projectId, accountId, requestedTab }: AccountDashboardAreaProps): JSX.Element {
    const { views, viewsLoading, viewsError, config, configLoading } = useValues(accountViewsLogic({ projectId }))
    const { setActiveTab } = useActions(customerAnalyticsAccountSceneLogic)
    const { loadViews } = useActions(accountViewsLogic({ projectId }))
    const { openDialog } = useActions(newAccountViewDialogLogic({ projectId, accountId }))
    const viewId = requestedTab.startsWith(VIEW_TAB_PREFIX) ? requestedTab.slice(VIEW_TAB_PREFIX.length) : null
    const view = viewId ? views.find((candidate) => candidate.id === viewId) : undefined
    const dashboardViews = views.filter((candidate) => candidate.engine === 'dashboards-v2')
    const defaultTabId = config?.account_detail_tabs.default_tab_id
    const fallbackView =
        dashboardViews.find((candidate) => `${VIEW_TAB_PREFIX}${candidate.id}` === defaultTabId) ?? dashboardViews[0]
    const opensFallback = view?.engine !== 'dashboards-v2' && !viewsLoading && !configLoading && !!fallbackView

    // Switching to dashboards v2 from a Markdown tab opens the default view, or the first one when the default is a Markdown tab.
    useEffect(() => {
        if (opensFallback && fallbackView) {
            setActiveTab(`${VIEW_TAB_PREFIX}${fallbackView.id}`)
        }
    }, [opensFallback, fallbackView, setActiveTab])

    if (view?.engine === 'dashboards-v2') {
        return <AccountDashboard key={view.id} projectId={projectId} viewId={view.id} />
    }

    if (opensFallback || (viewsLoading && !views.length) || configLoading) {
        return <Skeleton className="m-4 h-64" />
    }

    if (viewId && !view && viewsLoading) {
        return <Skeleton className="m-4 h-64" />
    }

    if (viewId && !view && viewsError) {
        return (
            <Item tone="destructive" size="sm" className="m-4 flex-wrap">
                <ItemContent>
                    <ItemDescription>Couldn't load the account views. Try again.</ItemDescription>
                </ItemContent>
                <ItemActions>
                    <Button variant="outline" onClick={loadViews} loading={viewsLoading}>
                        Try again
                    </Button>
                </ItemActions>
            </Item>
        )
    }

    return (
        <Empty className="m-4 w-auto flex-1">
            <EmptyHeader>
                <IconStack>
                    <IconStackItem color="var(--color-product-customer-analytics-light)">
                        <IconDashboard />
                    </IconStackItem>
                </IconStack>
                <EmptyTitle>No view open</EmptyTitle>
                <EmptyDescription>Pick a view from Account views, or create one.</EmptyDescription>
            </EmptyHeader>
            <EmptyContent>
                <Button variant="primary" onClick={openDialog} data-attr="account-dashboard-empty-new-view">
                    <IconPlus />
                    New view
                </Button>
            </EmptyContent>
        </Empty>
    )
}
