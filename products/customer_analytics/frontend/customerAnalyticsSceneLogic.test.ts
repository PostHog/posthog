import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { sceneLogic } from 'scenes/sceneLogic'
import { emptySceneParams } from 'scenes/scenes'
import { Scene } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { initKeaTests } from '~/test/init'

import { customerAnalyticsSceneLogic } from './customerAnalyticsSceneLogic'

describe('customerAnalyticsSceneLogic', () => {
    let logic: ReturnType<typeof customerAnalyticsSceneLogic.build>

    beforeEach(() => {
        initKeaTests()
        localStorage.clear()
        sceneLogic.mount()
        router.actions.push(urls.customerAnalytics())
        logic = customerAnalyticsSceneLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        localStorage.clear()
    })

    describe('filterTestAccounts', () => {
        it('defaults to true', () => {
            expectLogic(logic).toMatchValues({
                filterTestAccounts: true,
            })
        })

        it('can be toggled off', async () => {
            await expectLogic(logic, () => {
                logic.actions.setFilterTestAccounts(false)
            }).toMatchValues({
                filterTestAccounts: false,
            })
        })

        it('can be toggled on', async () => {
            logic.actions.setFilterTestAccounts(false)

            await expectLogic(logic, () => {
                logic.actions.setFilterTestAccounts(true)
            }).toMatchValues({
                filterTestAccounts: true,
            })
        })
    })

    describe('page name', () => {
        it.each([
            ['customerAnalyticsDashboard', false, 'people', 'Customer analytics'],
            ['customerAnalyticsFeed', false, 'people', 'Customer analytics'],
            ['customerAnalyticsDashboard', true, 'people', 'Overview'],
            ['customerAnalyticsFeed', true, 'people', 'Feed'],
            ['customerAnalyticsFeed', true, 'products', 'Customer analytics'],
        ] as const)(
            'names the %s breadcrumb when today-rail-nav is %s and the %s pane is open',
            (sceneKey, todayRailNav, pane, name) => {
                featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.TODAY_RAIL_NAV]: todayRailNav })
                todayShellLogic.actions.setPickedPane(pane)
                sceneLogic.actions.setScene(Scene.CustomerAnalytics, sceneKey, emptySceneParams)

                expect(logic.values.breadcrumbs[0].name).toEqual(name)
            }
        )
    })

    describe('URL sync', () => {
        it('activates the Requests tab for its scene key', () => {
            sceneLogic.actions.setScene(Scene.CustomerAnalytics, 'customerAnalyticsFeatureRequests', emptySceneParams)

            expectLogic(logic).toMatchValues({ activeTab: 'feature_requests' })
        })

        it('activates the Tasks tab for its scene key', () => {
            sceneLogic.actions.setScene(Scene.CustomerAnalytics, 'customerAnalyticsTasks', emptySceneParams)

            expectLogic(logic).toMatchValues({ activeTab: 'tasks' })
        })

        it.each([
            [
                'Customer analytics on and csp off',
                urls.customerAnalyticsDashboard(),
                { [FEATURE_FLAGS.CUSTOMER_ANALYTICS]: true },
            ],
            [
                'both flags on',
                urls.customerAnalyticsAccounts(),
                { [FEATURE_FLAGS.CUSTOMER_ANALYTICS]: true, [FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP]: true },
            ],
            ['Customer analytics off', urls.customerAnalyticsAccounts(), {}],
        ])('with %s, the accounts URL lands on %s', (_, pathname, flags) => {
            featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)

            router.actions.push(urls.customerAnalyticsAccounts())

            expect(removeProjectIdIfPresent(router.values.location.pathname)).toEqual(pathname)
        })

        it('redirects the accounts URL when the flags load after it', () => {
            router.actions.push(urls.customerAnalyticsAccounts())

            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.CUSTOMER_ANALYTICS], {
                [FEATURE_FLAGS.CUSTOMER_ANALYTICS]: true,
            })

            expect(removeProjectIdIfPresent(router.values.location.pathname)).toEqual(urls.customerAnalyticsDashboard())
        })

        it('activates the Accounts tab for the account detail scene key', () => {
            sceneLogic.actions.setScene(Scene.CustomerAnalyticsAccount, 'customerAnalyticsAccount', emptySceneParams)

            expectLogic(logic).toMatchValues({ activeTab: 'accounts' })
        })

        // Regression: the date and test-account writers rebuilt the URL from the path and the
        // search params alone, so they silently dropped the Accounts tab's `#view=` state.
        it('keeps the view hash when writing filter_test_accounts back to the URL', () => {
            router.actions.push(urls.customerAnalyticsAccounts(), {}, { view: { assignmentStatus: 'assigned' } })

            logic.actions.setFilterTestAccounts(false)

            expect(router.values.hashParams.view).toEqual({ assignmentStatus: 'assigned' })
        })

        it('reads filter_test_accounts from URL', () => {
            expectLogic(logic).toMatchValues({
                filterTestAccounts: true,
            })

            router.actions.push(urls.customerAnalytics(), {
                filter_test_accounts: 'false',
            })

            expectLogic(logic).toMatchValues({
                filterTestAccounts: false,
            })
        })
    })
})
