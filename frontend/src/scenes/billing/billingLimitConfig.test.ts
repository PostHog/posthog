import { BillingProductV2Type, BillingType, StartupProgramLabel } from '~/types'

import {
    BillingLimitConfig,
    getBillingLimitConfig,
    MAX_BILLING_LIMIT,
    POSTHOG_CODE_USAGE_PRODUCT_KEY,
} from './billingLimitConfig'

describe('getBillingLimitConfig', () => {
    const getConfig = (
        productType: string,
        startupProgramLabel: StartupProgramLabel | null,
        limits: { customLimitUsd?: number | null; billingLimitNextPeriod?: number | null } = {}
    ): BillingLimitConfig =>
        getBillingLimitConfig({
            billing: { startup_program_label: startupProgramLabel } as BillingType,
            product: { type: productType } as BillingProductV2Type,
            customLimitUsd: limits.customLimitUsd ?? null,
            billingLimitNextPeriod: limits.billingLimitNextPeriod ?? null,
        })

    it('caps Desktop for startup program customers and explains why', () => {
        const config = getConfig(POSTHOG_CODE_USAGE_PRODUCT_KEY, StartupProgramLabel.YC)
        expect(config.max).toBe(500)
        expect(config.removalDisabledReason).toBeTruthy()
        expect(config.help).toContain('Desktop billing limits')
        expect(config.help).toContain('$500')
        expect(config.maxExceededError).toContain('Desktop billing limits')
        expect(config.maxExceededError).toContain('$500')
    })

    it.each([
        ['posthog_code_usage', null],
        ['replay_vision', null],
        ['replay_vision', StartupProgramLabel.YC],
        ['product_analytics', null],
    ])('does not cap %s with startup program label %s', (productType, startupProgramLabel) => {
        const config = getConfig(productType, startupProgramLabel)
        expect(config.max).toBe(MAX_BILLING_LIMIT)
        expect(config.removalDisabledReason).toBeNull()
        expect(config.help).toBeNull()
    })

    it.each([
        [POSTHOG_CODE_USAGE_PRODUCT_KEY, 750, 500, 'The $500 limit starts next period.'],
        [POSTHOG_CODE_USAGE_PRODUCT_KEY, 750, null, 'future edits must be $500 or less.'],
        [POSTHOG_CODE_USAGE_PRODUCT_KEY, 750, 600, 'future edits must be $500 or less.'],
        [POSTHOG_CODE_USAGE_PRODUCT_KEY, null, 400, null],
    ])(
        'for %s with current limit %p and next period limit %p, above-cap notice includes %p',
        (productType, customLimitUsd, billingLimitNextPeriod, expectedNotice) => {
            const config = getConfig(productType, StartupProgramLabel.YC, {
                customLimitUsd,
                billingLimitNextPeriod,
            })
            if (expectedNotice) {
                expect(config.currentAboveMaxNotice).toContain(expectedNotice)
            } else {
                expect(config.currentAboveMaxNotice).toBeNull()
            }
        }
    )
})
