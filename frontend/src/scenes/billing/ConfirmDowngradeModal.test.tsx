import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_PROJECT, MOCK_DEFAULT_TEAM } from 'lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import {
    billingLogic,
    GRANDFATHERED_EVENTS_RETENTION_PLAN_KEY,
    GRANDFATHERED_EVENTS_RETENTION_WITH_PACKAGE_PLAN_KEY,
} from 'lib/logic/billing/billingLogic'

import { billingJson } from '~/mocks/fixtures/_billing'
import { defaultPlatformAddons } from '~/mocks/fixtures/_billing_platform_addons'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AvailableFeature, BillingFeatureType, BillingPlan, BillingPlanType, BillingProductV2AddonType } from '~/types'

import { billingProductLogic } from './billingProductLogic'
import { ConfirmDowngradeModal } from './ConfirmDowngradeModal'
import { EventsRetentionDowngradeNotice } from './EventsRetentionDowngradeNotice'

const RETENTION_ENDS = /ends that permanently/
const RETENTION_NOTICE = /events data retention/
const NO_NOTICE = /^$/
const TWO_YEAR_PLAN_KEY = 'paid-20261105'
const FREE_PLAN_KEY = 'free-20230117'
const SCALE_PLAN_KEY = 'scale-addon-20250429'
const PACKAGE_YEARS: Partial<Record<BillingPlan, number>> = {
    [BillingPlan.Boost]: 3,
    [BillingPlan.Teams]: 3,
    [BillingPlan.Scale]: 5,
}

const retentionFeature = (years: number): BillingFeatureType => ({
    key: AvailableFeature.PRODUCT_ANALYTICS_DATA_RETENTION,
    name: 'Data retention',
    limit: years,
    unit: 'years',
})

const platformAddon = (type: BillingPlan, subscribed: boolean): BillingProductV2AddonType => {
    const addon = defaultPlatformAddons.find((addon) => addon.type === type)!
    return {
        ...addon,
        subscribed,
        plans: addon.plans.map((plan) => ({
            ...plan,
            current_plan: subscribed,
            features: [...plan.features, retentionFeature(PACKAGE_YEARS[type]!)],
        })),
    }
}

const analyticsPlanYears = (planKey: string): number => (planKey === TWO_YEAR_PLAN_KEY ? 2 : 7)

const currentAnalyticsPlan = (planKey: string): BillingPlanType => {
    const paidPlan = billingJson.products[0].plans[1]
    return {
        ...paidPlan,
        plan_key: planKey,
        current_plan: true,
        features: [
            ...paidPlan.features.filter((feature) => feature.key !== AvailableFeature.PRODUCT_ANALYTICS_DATA_RETENTION),
            retentionFeature(analyticsPlanYears(planKey)),
        ],
    }
}

const boost = platformAddon(BillingPlan.Boost, false)

const seedBilling = async (
    analyticsPlanKey: string,
    currentPackage: BillingPlan,
    subscriptionLevel: 'paid' | 'custom' = 'paid',
    orgRetentionYears: number = Math.max(PACKAGE_YEARS[currentPackage]!, analyticsPlanYears(analyticsPlanKey))
): Promise<BillingProductV2AddonType> => {
    const currentAddon = platformAddon(currentPackage, true)
    // Billing lists only the default free plan and the customer's own plan.
    const analyticsPlans = [
        { ...billingJson.products[0].plans[0], current_plan: false },
        currentAnalyticsPlan(analyticsPlanKey),
    ]
    initKeaTests(true, MOCK_DEFAULT_TEAM, MOCK_DEFAULT_PROJECT, {
        ...MOCK_DEFAULT_ORGANIZATION,
        available_product_features: [retentionFeature(orgRetentionYears)],
    })
    useMocks({
        get: {
            '/api/organizations/:organization_id/billing/': () => [
                200,
                {
                    ...billingJson,
                    subscription_level: subscriptionLevel,
                    products: billingJson.products.map((product) =>
                        product.type === 'product_analytics'
                            ? { ...product, plans: analyticsPlans }
                            : product.type === 'platform_and_support'
                              ? { ...product, addons: [boost, currentAddon] }
                              : product
                    ),
                },
            ],
            '/api/organizations/:organization_id/events_retention_setting/downgrade_deletion_count/': {
                retention_months: 36,
                events_deleted: 1200,
            },
        },
    })
    billingLogic.mount()
    await expectLogic(billingLogic, () => billingLogic.actions.loadBilling()).toFinishAllListeners()
    return currentAddon
}

const shownRetentionNotice = (): string => screen.queryByText(RETENTION_NOTICE)?.textContent ?? ''

describe('events retention notices on package and plan changes', () => {
    afterEach(cleanup)

    it.each([
        {
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_PLAN_KEY,
            current: BillingPlan.Scale,
            orgRetentionYears: 7,
            notice: NO_NOTICE,
        },
        {
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_WITH_PACKAGE_PLAN_KEY,
            current: BillingPlan.Scale,
            orgRetentionYears: 7,
            notice: NO_NOTICE,
        },
        {
            analyticsPlanKey: TWO_YEAR_PLAN_KEY,
            current: BillingPlan.Scale,
            orgRetentionYears: 5,
            notice: /from 5\syears to 3\syears/,
        },
        { analyticsPlanKey: TWO_YEAR_PLAN_KEY, current: BillingPlan.Teams, orgRetentionYears: 3, notice: NO_NOTICE },
        { analyticsPlanKey: TWO_YEAR_PLAN_KEY, current: BillingPlan.Teams, orgRetentionYears: 7, notice: NO_NOTICE },
    ])(
        'shows a notice matching $notice when $analyticsPlanKey with $orgRetentionYears years of retention switches from $current to Boost',
        async ({ analyticsPlanKey, current, orgRetentionYears, notice }) => {
            await seedBilling(analyticsPlanKey, current, 'paid', orgRetentionYears)
            const logic = billingProductLogic({ product: boost })
            logic.mount()
            logic.actions.showConfirmDowngradeModal()
            render(
                <Provider>
                    <ConfirmDowngradeModal product={boost} />
                </Provider>
            )

            expect(screen.getByText('Downgrade to Boost?')).toBeInTheDocument()
            expect(shownRetentionNotice()).toMatch(notice)
        }
    )

    it.each([
        {
            change: 'removing the package',
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_WITH_PACKAGE_PLAN_KEY,
            plansAfter: [null],
            notice: RETENTION_ENDS,
        },
        {
            change: 'removing the package',
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_PLAN_KEY,
            plansAfter: [GRANDFATHERED_EVENTS_RETENTION_PLAN_KEY],
            notice: NO_NOTICE,
        },
        {
            change: 'removing the package',
            analyticsPlanKey: TWO_YEAR_PLAN_KEY,
            plansAfter: [TWO_YEAR_PLAN_KEY],
            notice: /from 5\syears to 2\syears/,
        },
        {
            change: 'cancelling everything',
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_PLAN_KEY,
            plansAfter: [FREE_PLAN_KEY],
            notice: RETENTION_ENDS,
        },
        {
            change: 'cancelling everything',
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_WITH_PACKAGE_PLAN_KEY,
            plansAfter: [FREE_PLAN_KEY],
            notice: RETENTION_ENDS,
        },
        {
            change: 'unsubscribing product analytics',
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_PLAN_KEY,
            plansAfter: [FREE_PLAN_KEY, SCALE_PLAN_KEY],
            notice: RETENTION_ENDS,
        },
        {
            change: 'unsubscribing product analytics',
            analyticsPlanKey: GRANDFATHERED_EVENTS_RETENTION_WITH_PACKAGE_PLAN_KEY,
            plansAfter: [FREE_PLAN_KEY, SCALE_PLAN_KEY],
            notice: RETENTION_ENDS,
        },
    ])(
        'shows a notice matching $notice when $change on $analyticsPlanKey',
        async ({ change, analyticsPlanKey, plansAfter, notice }) => {
            const currentAddon = await seedBilling(
                analyticsPlanKey,
                BillingPlan.Scale,
                change === 'unsubscribing product analytics' ? 'custom' : 'paid'
            )
            const logic = billingProductLogic({
                product: change === 'removing the package' ? currentAddon : billingJson.products[0],
            })
            logic.mount()
            expect(logic.values.eventsRetentionPlansAfterUnsubscribe?.map((plan) => plan?.plan_key ?? null)).toEqual(
                plansAfter
            )
            render(
                <Provider>
                    <EventsRetentionDowngradeNotice
                        plansAfterChange={logic.values.eventsRetentionPlansAfterUnsubscribe!}
                    />
                </Provider>
            )

            expect(shownRetentionNotice()).toMatch(notice)
        }
    )
})
