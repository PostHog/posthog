/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { SignalReportRefundSummaryResponseApi } from 'products/signals/frontend/generated/api.schemas'

import { inboxUsageLogic } from './inboxUsageLogic'

const CREDITS_PER_PR = 1500

const mockUsageEndpoints = (
    currentUsage: number,
    summary: Omit<SignalReportRefundSummaryResponseApi, 'credited_refund_count' | 'quota_limited'> &
        Partial<Pick<SignalReportRefundSummaryResponseApi, 'quota_limited'>>,
    usageLimit?: number
): void => {
    useMocks({
        get: {
            '/api/organizations/:organization_id/billing/': () => [
                200,
                {
                    products: [
                        {
                            type: 'inbox',
                            display_divisor: CREDITS_PER_PR,
                            current_usage: currentUsage,
                            usage_limit: usageLimit,
                        },
                    ],
                },
            ],
            '/api/projects/:team_id/signals/reports/refund-summary/': () => [
                200,
                { credited_refund_count: summary.credited_credits / CREDITS_PER_PR, quota_limited: false, ...summary },
            ],
        },
    })
}

// $0.01 per credit after a free first tier: 3 free PRs, then $15 per PR.
const PRICED_INBOX_PRODUCT = {
    type: 'inbox',
    subscribed: true,
    display_divisor: CREDITS_PER_PR,
    current_usage: 3 * CREDITS_PER_PR,
    tiers: [
        { unit_amount_usd: '0', up_to: 3 * CREDITS_PER_PR },
        { unit_amount_usd: '0.01', up_to: null },
    ],
}

const mountPriced = async ({
    saveStatus = 200,
    onSave,
    customLimitUsd,
    perCreditUsd = '0.01',
    usageBasedStartDate,
    usageBasedLimitUsd,
}: {
    saveStatus?: number
    onSave?: (body: Record<string, any>) => void
    customLimitUsd?: number
    perCreditUsd?: string
    usageBasedStartDate?: string
    usageBasedLimitUsd?: number
} = {}): Promise<ReturnType<typeof inboxUsageLogic.build>> => {
    const product = {
        ...PRICED_INBOX_PRODUCT,
        tiers: [PRICED_INBOX_PRODUCT.tiers[0], { unit_amount_usd: perCreditUsd, up_to: null }],
    }
    useMocks({
        get: {
            '/api/organizations/:organization_id/billing/': () => [
                200,
                {
                    products: usageBasedStartDate
                        ? [product, { type: 'inbox_usage', current_usage: 0, current_amount_usd: '0' }]
                        : [product],
                    custom_limits_usd: {
                        ...(customLimitUsd != null ? { inbox: customLimitUsd } : {}),
                        ...(usageBasedLimitUsd != null ? { inbox_usage: usageBasedLimitUsd } : {}),
                    },
                    usage_summary: usageBasedStartDate
                        ? { signals_spend_credits: { billing_start_date: usageBasedStartDate } }
                        : {},
                },
            ],
            '/api/projects/:team_id/signals/reports/refund-summary/': () => [
                200,
                { period_billable_credits: 0, credited_credits: 0, credited_refund_count: 0, quota_limited: false },
            ],
        },
        patch: {
            '/api/organizations/:organization_id/billing///': async ({ request }) => {
                onSave?.((await request.json()) as Record<string, any>)
                return saveStatus === 200
                    ? [200, { products: [product], custom_limits_usd: { inbox: 75 } }]
                    : [saveStatus, { attr: 'custom_limits_usd', detail: 'Rejected.' }]
            },
        },
    })
    featureFlagLogic.mount()
    setRefundsFlag()
    const logic = inboxUsageLogic()
    logic.mount()
    await expectLogic(logic).toFinishAllListeners()
    return logic
}

const setRefundsFlag = (): void => {
    featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SIGNALS_PR_REFUNDS], {
        [FEATURE_FLAGS.SIGNALS_PR_REFUNDS]: true,
    })
}

const mountWithUsage = async (
    currentUsage: number,
    summary: Omit<SignalReportRefundSummaryResponseApi, 'credited_refund_count' | 'quota_limited'> &
        Partial<Pick<SignalReportRefundSummaryResponseApi, 'quota_limited'>>,
    usageLimit?: number
): Promise<ReturnType<typeof inboxUsageLogic.build>> => {
    mockUsageEndpoints(currentUsage, summary, usageLimit)
    featureFlagLogic.mount()
    setRefundsFlag()
    const logic = inboxUsageLogic()
    logic.mount()
    await expectLogic(logic).toFinishAllListeners()
    return logic
}

const mockSpendBilling = (cutoff: string | undefined, discountPercent = 0, credits: number | null = 1234): void => {
    useMocks({
        get: {
            '/api/organizations/:organization_id/billing/': () => [
                200,
                {
                    products: [
                        PRICED_INBOX_PRODUCT,
                        { type: 'inbox_usage', current_usage: credits, current_amount_usd: '12.34' },
                    ],
                    discount_percent: discountPercent,
                    usage_summary: {
                        signals_spend_credits: { billing_start_date: cutoff },
                    },
                },
            ],
        },
    })
}

describe('inboxUsageLogic', () => {
    let logic: ReturnType<typeof inboxUsageLogic.build> | undefined

    beforeEach(() => {
        // featureFlagLogic persists to localStorage, which jsdom keeps across tests — without
        // clearing, a flag set in one test leaks into the next test's mount-time state.
        localStorage.clear()
        initKeaTests()
    })

    it.each([undefined, '2099-01-01', '2020-01-01'])(
        'selects the spend product only after its Billing cutoff (%s)',
        async (cutoff) => {
            mockSpendBilling(cutoff)
            logic = inboxUsageLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.spendProduct?.type ?? null).toBe(cutoff === '2020-01-01' ? 'inbox_usage' : null)
            expect(logic.values.product?.type).toBe('inbox')
        }
    )

    afterEach(() => {
        logic?.unmount()
        jest.useRealTimers()
        jest.restoreAllMocks()
    })

    it.each<[number, number | null, number | null]>([
        [0, 100, 100],
        [30, 100, 100],
        [100, 100, 100],
        [30, null, null],
        [0, 0, 0],
    ])(
        'shows recorded credits independently of the account discount (%s%%, %s credits)',
        async (discountPercent, credits, expected) => {
            jest.useFakeTimers({ advanceTimers: true, now: new Date('2026-06-11T12:00:00Z') })
            mockSpendBilling('2026-06-10', discountPercent, credits)
            logic = inboxUsageLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.spendCredits).toBe(expected)
        }
    )

    it('switches meters and refreshes quota at UTC midnight, ignoring a pending legacy response', async () => {
        jest.useFakeTimers({ advanceTimers: true, now: new Date('2026-06-09T23:59:00Z') })
        mockSpendBilling('2026-06-10')
        let finishLegacyRequest!: () => void
        let legacyRequestStarted!: () => void
        const legacyRequest = new Promise<void>((resolve) => (finishLegacyRequest = resolve))
        const legacyRequested = new Promise<void>((resolve) => (legacyRequestStarted = resolve))
        let requestCount = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/refund-summary/': async () => {
                    const quotaLimited = Date.now() < Date.parse('2026-06-10T00:00:00Z')
                    if (++requestCount === 2) {
                        legacyRequestStarted()
                        await legacyRequest
                    }
                    return [
                        200,
                        {
                            period_billable_credits: 4500,
                            credited_credits: 0,
                            credited_refund_count: 0,
                            quota_limited: quotaLimited,
                        },
                    ]
                },
            },
        })
        featureFlagLogic.mount()
        setRefundsFlag()
        logic = inboxUsageLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        const billing = logic.values.billing
        expect(logic.values.spendProduct).toBeNull()
        expect(logic.values.quotaLimited).toBe(true)

        logic.actions.loadRefundSummary()
        await legacyRequested

        jest.advanceTimersByTime(Date.parse('2026-06-10T00:00:00Z') - Date.now())

        expect(logic.values.billing).toBe(billing)
        expect(logic.values.spendProduct?.type).toBe('inbox_usage')
        expect(logic.values.refundSummaryLoading).toBe(true)
        expect(logic.values.quotaLimited).toBe(false)
        await expectLogic(logic).toDispatchActions(['loadRefundSummarySuccess'])
        expect(logic.values.quotaLimited).toBe(false)

        finishLegacyRequest()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.quotaLimited).toBe(false)
    })

    it('refreshes the meter when a background tab becomes visible after cutoff', async () => {
        jest.useFakeTimers({ advanceTimers: true, now: new Date('2026-06-09T23:59:00Z') })
        mockSpendBilling('2026-06-10')
        logic = inboxUsageLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        const billing = logic.values.billing
        expect(logic.values.spendProduct).toBeNull()

        jest.setSystemTime(new Date('2026-06-10T12:00:00Z'))
        jest.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
        document.dispatchEvent(new Event('visibilitychange'))

        expect(logic.values.billing).toBe(billing)
        expect(logic.values.spendProduct?.type).toBe('inbox_usage')
    })

    // createdPrs must read `max(billing's recorded usage, live billable credits)`, the gross total
    // the billing page shows: recorded usage lags up to a day, so a just-created PR (and its same-day
    // excluded-path refund) is only visible through the live count. usedPrs must subtract credited
    // refunds, because the quota check does, so a refund frees a slot. Each row pins one side of that
    // contract.
    it.each([
        // [case, billing current_usage, live period credits, credited credits, created, refunded, used]
        ['counts a just-created PR that billing has not recorded yet', 1500, 3000, 0, 2, 0, 2],
        ['drops when a same-day refund removes the PR from live usage', 1500, 1500, 0, 1, 0, 1],
        ['nets credited-path refunds out of the limit count', 9000, 9000, 1500, 6, 1, 5],
        ['clamps at zero when credited refunds exceed billed usage', 0, 1500, 3000, 1, 2, 0],
    ])(
        '%s',
        async (
            _case,
            currentUsage,
            periodBillableCredits,
            creditedCredits,
            expectedCreatedPrs,
            expectedRefundedPrs,
            expectedUsedPrs
        ) => {
            logic = await mountWithUsage(currentUsage, {
                period_billable_credits: periodBillableCredits,
                credited_credits: creditedCredits,
            })

            expect(logic.values).toMatchObject({
                createdPrs: expectedCreatedPrs,
                refundedPrs: expectedRefundedPrs,
                usedPrs: expectedUsedPrs,
            })
        }
    )

    // The quota cron reacts after the fact, so usage runs past the limit before agents pause. The
    // widget must report that overshoot instead of capping it at the limit.
    it('reports usage past the limit instead of capping it', async () => {
        logic = await mountWithUsage(
            53 * CREDITS_PER_PR,
            { period_billable_credits: 53 * CREDITS_PER_PR, credited_credits: 0 },
            50 * CREDITS_PER_PR
        )

        expect(logic.values.usedPrs).toBe(53)
        expect(logic.values.limitPrs).toBe(50)
        expect(logic.values.status).toBe('limit')
    })

    // The refunds flag is keyed on the organization group, so on a fresh pageload it resolves
    // only after mount (once posthog-js registers the group and re-fetches flags). A mount-time
    // load alone would skip the summary forever, pinning the widget to billing's lagging
    // recorded usage until an unrelated archive re-triggered the loader.
    it('loads the refund summary when the flag arrives after mount', async () => {
        mockUsageEndpoints(1500, { period_billable_credits: 6000, credited_credits: 0 })
        featureFlagLogic.mount()
        logic = inboxUsageLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.refundSummary).toBeNull()
        expect(logic.values.usedPrs).toBe(1)

        setRefundsFlag()
        await expectLogic(logic).toDispatchActions(['loadRefundSummary'])
        // The already-rendered card must not collapse into a skeleton while the late-triggered
        // summary load is in flight — the count updates in place once it lands.
        expect(logic.values.isLoading).toBe(false)
        await expectLogic(logic).toDispatchActions(['loadRefundSummarySuccess'])

        expect(logic.values.usedPrs).toBe(4)
    })

    // The enforcement flag and the refunds flag roll out independently; an enforcement-only org
    // still needs the summary loaded, or quota_limited never reaches the paused banner.
    it('loads the summary and surfaces quotaLimited with only the enforcement flag on', async () => {
        mockUsageEndpoints(1500, { period_billable_credits: 1500, credited_credits: 0, quota_limited: true })
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SELF_DRIVING_QUOTA_ENFORCEMENT], {
            [FEATURE_FLAGS.SELF_DRIVING_QUOTA_ENFORCEMENT]: true,
        })
        logic = inboxUsageLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadRefundSummarySuccess'])
        expect(logic.values.quotaLimited).toBe(true)
    })

    // A rejected save that closes the modal reads as a saved limit while the agents stay paused.
    it.each([
        [
            'closes the modal and reloads the paused state when the save lands',
            200,
            undefined,
            false,
            ['loadRefundSummary'],
            { inbox: 75 },
        ],
        ['keeps the modal open when billing rejects the save', 400, undefined, true, [], { inbox: 75 }],
        [
            'sets the usage-based limit too once billing has moved the organization onto it',
            200,
            '2099-01-01',
            false,
            ['loadRefundSummary'],
            { inbox: 75, inbox_usage: 75 },
        ],
        [
            'sets only the usage-based limit once usage-based pricing has started',
            200,
            '2020-01-01',
            false,
            ['loadRefundSummary'],
            { inbox_usage: 75 },
        ],
    ])('%s', async (_case, saveStatus, usageBasedStartDate, expectedModalOpen, expectedFollowUps, expectedLimits) => {
        const savedBodies: Record<string, any>[] = []
        logic = await mountPriced({ saveStatus, usageBasedStartDate, onSave: (body) => savedBodies.push(body) })
        logic.actions.openModal()
        logic.actions.setLimitFormValue('usd', 75)

        await expectLogic(logic, () => logic?.actions.submitLimitForm())
            .toDispatchActions([...expectedFollowUps, 'submitLimitFormSuccess'])
            .toFinishAllListeners()

        expect(logic.values.isModalOpen).toBe(expectedModalOpen)
        expect(savedBodies).toEqual([{ custom_limits_usd: expectedLimits }])
    })

    it.each([
        ['edits the per-PR limit before usage-based pricing starts', '2099-01-01', 10],
        ['edits the usage-based limit once usage-based pricing has started', '2020-01-01', 40],
    ])('%s', async (_case, usageBasedStartDate, expectedLimitUsd) => {
        logic = await mountPriced({ customLimitUsd: 10, usageBasedLimitUsd: 40, usageBasedStartDate })

        logic.actions.openModal()

        expect(logic.values.customLimitUsd).toBe(expectedLimitUsd)
        expect(logic.values.limitForm.usd).toBe(expectedLimitUsd)
    })

    it('rejects a dollar limit above the billing ceiling', async () => {
        logic = await mountPriced()
        logic.actions.openModal()

        logic.actions.setLimitFormValue('usd', 50000)
        expect(logic.values.limitFormValidationErrors.usd).toBeUndefined()

        logic.actions.setLimitFormValue('usd', 50001)
        expect(logic.values.limitFormValidationErrors.usd).toBe('Maximum is $50,000')
    })

    it.each([
        // [case, price per credit, dollar limit, expected PRs (3 free + billable)]
        ['stops at the PR that reaches a limit that is a multiple of the price', '0.01', 75, 8],
        ['counts the PR that crosses the limit', '0.01', 25, 5],
        ['adds no PR for float error in the price', '0.009', 27, 5],
    ])('%s', async (_case, perCreditUsd, customLimitUsd, expectedPrs) => {
        logic = await mountPriced({ customLimitUsd, perCreditUsd })
        expect(logic.values.limitPrs).toBe(expectedPrs)

        logic.actions.openModal()
        expect(logic.values.limitForm.usd).toBe(customLimitUsd)
        expect(logic.values.estimatedPrs).toBe(expectedPrs)
    })

    // The org-keyed refunds flag resolves late on the client, so the client can fire the summary
    // request while the server (re-checking the same flag) still returns 404. That mismatch must
    // degrade to a null summary — falling back to billing's own usage — not bubble up as an
    // uncaught error into error tracking.
    it('degrades to null when the server returns 404 for the refund summary', async () => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/billing/': () => [
                    200,
                    { products: [{ type: 'inbox', display_divisor: CREDITS_PER_PR, current_usage: 1500 }] },
                ],
                '/api/projects/:team_id/signals/reports/refund-summary/': () => [
                    404,
                    { detail: 'PR refunds are not enabled for this organization.' },
                ],
                '/api/projects/:team_id/signals/config/': () => [
                    200,
                    { id: 'cfg-1', default_autostart_priority: 'P4' },
                ],
            },
        })
        featureFlagLogic.mount()
        setRefundsFlag()
        logic = inboxUsageLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadRefundSummarySuccess']).toFinishAllListeners()
        expect(logic.values.refundSummary).toBeNull()
        // Widget still renders from billing's recorded usage rather than tearing down. Billing loads
        // via afterMount independently of the refund summary, so wait for all loaders above before
        // reading usedPrs, which depends on both.
        expect(logic.values.usedPrs).toBe(1)
    })
})
