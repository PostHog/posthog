import { useValues } from 'kea'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { countryCodeToFlag } from 'lib/utils/country'
import { AuthBanner } from 'scenes/authentication/shared/authScene/AuthBanner'
import { pendingOAuthConnectionLogic } from 'scenes/authentication/shared/pendingOAuthConnectionLogic'

import { authLogic } from '../authLogic'

// pinned: autocapture `data-attr` value
const CONTINUE_DATA_ATTR = 'auth-other-region-account-continue'

export function OtherRegionAccountNotice({ className }: { className?: string }): JSX.Element | null {
    const { otherRegionAccount } = useValues(authLogic)
    const { pendingConnection } = useValues(pendingOAuthConnectionLogic)

    if (!otherRegionAccount) {
        return null
    }
    const { region, switchUrl } = otherRegionAccount
    const clientName = pendingConnection?.clientName ?? 'your app'

    return (
        <AuthBanner variant="note" icon={countryCodeToFlag(region)} className={className}>
            <p className="m-0">{`This email has a PostHog account in the ${region} region.`}</p>
            {switchUrl ? (
                <LemonButton
                    type="primary"
                    to={switchUrl}
                    disableClientSideRouting
                    data-attr={CONTINUE_DATA_ATTR}
                    className="mt-2"
                >
                    {`Continue in the ${region} region`}
                </LemonButton>
            ) : (
                <p className="m-0 mt-1">{`To use it, start again from ${clientName} and pick the ${region} region.`}</p>
            )}
        </AuthBanner>
    )
}
