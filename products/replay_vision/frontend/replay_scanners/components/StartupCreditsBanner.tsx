import { useValues } from 'kea'

import { LemonBanner, Link } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { ProductKey } from '~/queries/schema/schema-general'

import { visionQuotaLogic } from '../../logics/visionQuotaLogic'
import { creditsToUsd } from '../../utils/credits'
import { hasCreditLimit } from '../../utils/quotaProjection'

// pinned: localStorage dismiss key, renaming shows the banner again to everyone who closed it
const DISMISS_KEY = 'replay-vision-startup-credits-banner'

export function StartupCreditsBanner(): JSX.Element | null {
    const { billing, quota, showUsd, billedLimitCredits } = useValues(visionQuotaLogic)

    if (!billing?.startup_program_label || !quota) {
        return null
    }

    const limitText = !hasCreditLimit(quota)
        ? 'No monthly spend limit is set.'
        : showUsd
          ? `Your monthly spend limit caps the bill at ${creditsToUsd(billedLimitCredits)}.`
          : null

    return (
        <LemonBanner type="info" dismissKey={DISMISS_KEY}>
            Startup program credits no longer cover Replay vision. Spend past the free monthly credits is charged to
            your card. {limitText}{' '}
            <Link
                to={urls.organizationBilling([ProductKey.REPLAY_VISION])}
                data-attr="vision-startup-credits-banner-billing"
            >
                Change your spend limit
            </Link>
        </LemonBanner>
    )
}
