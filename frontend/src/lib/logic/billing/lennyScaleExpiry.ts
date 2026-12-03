import { OrganizationMembershipLevel } from 'lib/constants'
import { Dayjs, dayjs } from 'lib/dayjs'
import { pluralize } from 'lib/utils/strings'

import { BillingType } from '~/types'

import type { BillingClaimedCouponApi } from 'products/billing/frontend/generated/api.schemas'

// in sync with LennyNewsletterStrategy.LENNY_FREE_SCALE_PLAN_KEY in billing
export const LENNY_FREE_SCALE_PLAN_KEY = 'scale-addon-lenny-20251024'
export const LENNY_NEWSLETTER_CAMPAIGN_SLUG = 'lenny'

const FIRST_NOTICE_DAYS = 30
const FINAL_NOTICE_HOURS = 48

export type LennyScaleExpiryWindow = 'first' | 'final'

export interface LennyScaleExpiry {
    expiresAt: string
    window: LennyScaleExpiryWindow
    hoursRemaining: number
}

export interface LennyScaleExpiryNotice {
    status: 'info' | 'warning'
    title: string
    message: string
    buttonCTA: string
}

export const hasFreeLennyScale = (billing: BillingType | null): boolean =>
    !!billing?.products?.some((product) =>
        product.addons?.some((addon) =>
            addon.plans?.some((plan) => plan.current_plan && plan.plan_key === LENNY_FREE_SCALE_PLAN_KEY)
        )
    )

// Only admins can read coupons and remove the add-on.
export const canSeeLennyScaleExpiry = (
    billing: BillingType | null,
    canAccessBilling: boolean,
    membershipLevel: OrganizationMembershipLevel | null | undefined
): boolean =>
    canAccessBilling && (membershipLevel ?? 0) >= OrganizationMembershipLevel.Admin && hasFreeLennyScale(billing)

/**
 * Billing switches free Lenny Scale to paid Scale at the start of the expiry date (UTC).
 * Like the billing reminder emails, only the earliest claimed coupon counts: an overdue coupon can convert Scale
 * before a later coupon expires, so the later date would be a false promise.
 */
export const getLennyScaleExpiry = (
    claimedCoupons: BillingClaimedCouponApi[] | null,
    now: Dayjs
): LennyScaleExpiry | null => {
    const expiryDates = (claimedCoupons ?? [])
        .filter(
            (coupon) =>
                coupon.campaign_slug === LENNY_NEWSLETTER_CAMPAIGN_SLUG &&
                coupon.status === 'claimed' &&
                !!coupon.expires_at
        )
        .map((coupon) => coupon.expires_at as string)
        .sort()
    if (expiryDates.length === 0) {
        return null
    }

    const expiresAt = expiryDates[0]
    const hoursRemaining = dayjs.utc(expiresAt).diff(now, 'hour', true)
    if (hoursRemaining <= 0) {
        return null
    }
    if (hoursRemaining <= FINAL_NOTICE_HOURS) {
        return { expiresAt, window: 'final', hoursRemaining }
    }
    if (hoursRemaining <= FIRST_NOTICE_DAYS * 24) {
        return { expiresAt, window: 'first', hoursRemaining }
    }
    return null
}

export const buildLennyScaleExpiryNotice = ({
    expiresAt,
    window,
    hoursRemaining,
}: LennyScaleExpiry): LennyScaleExpiryNotice => {
    const expiryDate = dayjs.utc(expiresAt).format('LL')
    const removeBefore = `To avoid the paid Scale add-on, remove Scale from your billing settings before ${expiryDate} (UTC).`

    if (window === 'final') {
        const timeRemaining =
            hoursRemaining < 24
                ? pluralize(Math.ceil(hoursRemaining), 'hour')
                : pluralize(Math.ceil(hoursRemaining / 24), 'day')
        return {
            status: 'warning',
            title: `Your Lenny's Newsletter deal ends in ${timeRemaining}. On ${expiryDate}, the Scale add-on switches from free to paid.`,
            message: `${removeBefore} Want to keep it? You don't need to do anything.`,
            buttonCTA: 'Manage Scale',
        }
    }

    return {
        status: 'info',
        title: `Your Lenny's Newsletter deal ends on ${expiryDate}. The Scale add-on then switches from free to paid, and your free tier limits go back to the standard limits.`,
        message: `If you want to keep Scale, you don't need to do anything. ${removeBefore} We recommend doing this at least a day in advance.`,
        buttonCTA: 'Review your add-ons',
    }
}
