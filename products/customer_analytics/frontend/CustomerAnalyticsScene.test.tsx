import '@testing-library/jest-dom'

import { act, cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'
import type { ReactNode } from 'react'

import api from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { emptySceneParams } from 'scenes/scenes'
import { Scene } from 'scenes/sceneTypes'

import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { insightsApi } from '~/scenes/insights/utils/api'
import { initKeaTests } from '~/test/init'

import { CustomerAnalyticsScene } from './CustomerAnalyticsScene'
import { customerAnalyticsSceneLogic } from './customerAnalyticsSceneLogic'

jest.mock('~/layout/scenes/components/FeaturePreviewSceneGate', () => ({
    FeaturePreviewSceneGate: ({ children }: { children: ReactNode }) => <>{children}</>,
}))
jest.mock('~/layout/scenes/components/SceneContent', () => ({
    SceneContent: ({ children }: { children: ReactNode }) => <>{children}</>,
}))
jest.mock('~/layout/scenes/components/SceneTitleSection', () => ({
    SceneTitleSection: ({ name, description }: { name: string; description?: string }) => (
        <>
            <h1>{name}</h1>
            {description && <p>{description}</p>}
        </>
    ),
}))
jest.mock('lib/components/NotFound', () => ({
    NotFound: () => <div data-attr="page-not-found" />,
}))
jest.mock('./CustomerAnalyticsFilters', () => ({ CustomerAnalyticsFilters: () => null }))
jest.mock('./components/AccountNotes/AccountNotesTabContent', () => ({ AccountNotesTabContent: () => null }))
jest.mock('./components/Accounts/AccountsTabContent', () => ({ AccountsTabContent: () => null }))
jest.mock('./components/Announcements/AnnouncementsTabContent', () => ({ AnnouncementsTabContent: () => null }))
jest.mock('./components/CustomerJourneys/CustomerJourneys', () => ({ CustomerJourneys: () => null }))
jest.mock('./components/CustomerJourneys/CustomerJourneySelect', () => ({ CustomerJourneySelect: () => null }))
jest.mock('./components/CustomerJourneys/DeleteJourneyButton', () => ({ DeleteJourneyButton: () => null }))
jest.mock('./components/CustomerTasks/CustomerTasksInbox', () => ({
    CustomerTasksInbox: () => <div data-attr="tasks-inbox" />,
}))
jest.mock('./components/FeatureRequests/FeatureRequestsTabContent', () => ({ FeatureRequestsTabContent: () => null }))
jest.mock('./components/Feed/FeedTabContent', () => ({ FeedTabContent: () => null }))
jest.mock('./components/FeedbackButton', () => ({ FeedbackButton: () => null }))
jest.mock('./components/Insights/ActiveUsersInsights', () => ({ ActiveUsersInsights: () => null }))
jest.mock('./components/Insights/SessionInsights', () => ({ SessionInsights: () => null }))
jest.mock('./components/Insights/SignupInsights', () => ({ SignupInsights: () => null }))

describe('CustomerAnalyticsScene', () => {
    beforeEach(() => {
        localStorage.clear()
        initKeaTests()
        featureFlagLogic.mount()
        sceneLogic.mount()
        customerAnalyticsSceneLogic.mount()
        sceneLogic.actions.setScene(Scene.CustomerAnalytics, 'customerAnalyticsTasks', emptySceneParams)
    })

    afterEach(() => {
        cleanup()
        customerAnalyticsSceneLogic.unmount()
        sceneLogic.unmount()
        featureFlagLogic.unmount()
    })

    it.each([
        [
            'customerAnalyticsTasks',
            '/customer_analytics/tasks',
            'Feature requests',
            '/customer_analytics/feature-requests',
        ],
        [
            'customerAnalyticsFeatureRequests',
            '/customer_analytics/feature-requests',
            'Tasks',
            '/customer_analytics/tasks',
        ],
    ])('does not carry task filters across tabs from %s', (scene, path, label, destination) => {
        router.actions.push(path, { status: 'open', archive: 'active', due: 'overdue', assignee: 'me' })
        sceneLogic.actions.setScene(Scene.CustomerAnalytics, scene, emptySceneParams)
        featureFlagLogic.actions.setFeatureFlags(
            [
                FEATURE_FLAGS.CUSTOMER_ANALYTICS,
                FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP,
                FEATURE_FLAGS.CUSTOMER_ANALYTICS_CUSTOMER_TASKS,
                FEATURE_FLAGS.CUSTOMER_ANALYTICS_FEATURE_REQUESTS,
            ],
            {
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS]: true,
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP]: true,
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS_CUSTOMER_TASKS]: true,
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS_FEATURE_REQUESTS]: true,
            }
        )
        render(
            <Provider>
                <CustomerAnalyticsScene />
            </Provider>
        )
        expect(screen.getByText(label).closest('a')).toHaveAttribute('href', `/project/997${destination}`)
    })

    it.each([
        ['people', false],
        ['products', true],
    ] as const)('in the Today rail with the %s pane open, shows the tab bar: %s', (pane, showsTabs) => {
        featureFlagLogic.actions.setFeatureFlags(
            [
                FEATURE_FLAGS.TODAY_RAIL_NAV,
                FEATURE_FLAGS.CUSTOMER_ANALYTICS,
                FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP,
                FEATURE_FLAGS.CUSTOMER_ANALYTICS_CUSTOMER_TASKS,
            ],
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS]: true,
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP]: true,
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS_CUSTOMER_TASKS]: true,
            }
        )

        todayShellLogic.mount()
        todayShellLogic.actions.setPickedPane(pane)

        render(
            <Provider>
                <CustomerAnalyticsScene />
            </Provider>
        )

        expect(!!document.querySelector('[data-attr="customer-analytics-tabs"]')).toBe(showsTabs)
        expect(document.querySelector('[data-attr="tasks-inbox"]')).toBeInTheDocument()
    })

    it.each([
        ['the tasks flag', FEATURE_FLAGS.CUSTOMER_ANALYTICS_CUSTOMER_TASKS],
        ['customer-analytics-csp', FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP],
    ])('shows the Tasks tab and inbox only while %s is on', (_, requiredFlag) => {
        const flags = {
            [FEATURE_FLAGS.CUSTOMER_ANALYTICS]: true,
            [FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP]: true,
            [FEATURE_FLAGS.CUSTOMER_ANALYTICS_CUSTOMER_TASKS]: true,
        }
        featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)

        const { rerender } = render(
            <Provider>
                <CustomerAnalyticsScene />
            </Provider>
        )

        expect(screen.getAllByText('Tasks')).toHaveLength(2)
        expect(document.querySelector('[data-attr="tasks-inbox"]')).toBeInTheDocument()

        const flagsWithoutRequired = { ...flags, [requiredFlag]: false }
        featureFlagLogic.actions.setFeatureFlags(Object.keys(flagsWithoutRequired), flagsWithoutRequired)
        rerender(
            <Provider>
                <CustomerAnalyticsScene />
            </Provider>
        )

        expect(document.querySelector('[data-attr="page-not-found"]')).toBeInTheDocument()
    })

    it('does not load journeys or capture a journey view on the Dashboard tab', async () => {
        jest.useFakeTimers()
        try {
            const listJourneys = jest.spyOn(api.customerJourneys, 'list').mockResolvedValue({
                count: 1,
                results: [{ id: 'journey-1', name: 'Onboarding', insight: 1 }],
            } as Awaited<ReturnType<typeof api.customerJourneys.list>>)
            jest.spyOn(insightsApi, 'getByNumericId').mockResolvedValue({
                id: 1,
                query: { kind: 'InsightVizNode', source: { kind: 'FunnelsQuery', series: [] } },
            } as unknown as Awaited<ReturnType<typeof insightsApi.getByNumericId>>)
            const capture = jest.spyOn(posthog, 'capture').mockImplementation()
            sceneLogic.actions.setScene(Scene.CustomerAnalytics, 'customerAnalyticsDashboard', emptySceneParams)
            featureFlagLogic.actions.setFeatureFlags(
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS, FEATURE_FLAGS.CUSTOMER_ANALYTICS_JOURNEYS],
                {
                    [FEATURE_FLAGS.CUSTOMER_ANALYTICS]: true,
                    [FEATURE_FLAGS.CUSTOMER_ANALYTICS_JOURNEYS]: true,
                }
            )

            render(
                <Provider>
                    <CustomerAnalyticsScene />
                </Provider>
            )
            await act(() => jest.advanceTimersByTimeAsync(1000))

            expect(listJourneys).not.toHaveBeenCalled()
            expect(capture).not.toHaveBeenCalledWith('customer journey viewed', expect.anything())
        } finally {
            jest.useRealTimers()
            jest.restoreAllMocks()
        }
    })
})
