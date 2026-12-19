import { dayjs } from 'lib/dayjs'

import type { BillingClaimedCouponApi } from 'products/billing/frontend/generated/api.schemas'

import { buildLennyScaleExpiryNotice, getLennyScaleExpiry } from './lennyScaleExpiry'

const NOW = dayjs.utc('2026-12-01T12:00:00Z')

const coupon = (overrides: Partial<BillingClaimedCouponApi>): BillingClaimedCouponApi => ({
    code: 'TEST-CODE',
    campaign_name: 'Test campaign',
    campaign_slug: 'lenny',
    claimed_at: '2025-12-01T12:00:00Z',
    expires_at: '2026-12-20',
    status: 'claimed',
    ...overrides,
})

describe('getLennyScaleExpiry', () => {
    it.each([
        { name: 'more than 30 days out', coupons: [coupon({ expires_at: '2027-01-01' })], expected: null },
        {
            name: 'within 30 days',
            coupons: [coupon({ expires_at: '2026-12-31' })],
            expected: { expiresAt: '2026-12-31', window: 'first' },
        },
        {
            name: 'within 48 hours of the UTC start of the expiry date',
            coupons: [coupon({ expires_at: '2026-12-03' })],
            expected: { expiresAt: '2026-12-03', window: 'final' },
        },
        { name: 'on the expiry date', coupons: [coupon({ expires_at: '2026-12-01' })], expected: null },
        {
            name: 'an overdue coupon before a later one',
            coupons: [coupon({ expires_at: '2026-12-20' }), coupon({ expires_at: '2026-11-30' })],
            expected: null,
        },
        {
            name: 'only another campaign',
            coupons: [coupon({ campaign_slug: 'lenny-summit', expires_at: '2026-12-10' })],
            expected: null,
        },
        {
            name: 'an expired coupon before a claimed one',
            coupons: [coupon({ status: 'expired', expires_at: '2026-11-30' }), coupon({ expires_at: '2026-12-10' })],
            expected: { expiresAt: '2026-12-10', window: 'first' },
        },
    ])('handles $name', ({ coupons, expected }) => {
        const expiry = getLennyScaleExpiry(coupons, NOW)

        if (expected === null) {
            expect(expiry).toBeNull()
        } else {
            expect(expiry).toMatchObject(expected)
        }
    })

    it('counts the last day of the final notice in hours', () => {
        const expiry = getLennyScaleExpiry([coupon({ expires_at: '2026-12-02' })], NOW)

        expect(expiry && buildLennyScaleExpiryNotice(expiry)).toMatchObject({
            status: 'warning',
            // pluralize joins the count and the unit with a no-break space.
            title: 'Your free Scale access ends in 12\u00a0hours',
            message: 'Scale becomes paid automatically. Remove it before December 2, 2026 (UTC) to avoid a charge.',
        })
    })
})
