import { useActions, useValues } from 'kea'

import { LemonBanner, LemonSelect } from '@posthog/lemon-ui'

import { EXPIRATION_PRESETS } from 'scenes/settings/user/personalAPIKeysUtils'

import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'
export function ServiceAccountKeyConfirmation(props: ServiceAccountLogicProps): JSX.Element {
    const { keyView, rollExpiration, keyWriteError, isKeySubmitting } = useValues(serviceAccountLogic(props))
    const { setRollExpiration } = useActions(serviceAccountLogic(props))
    const rolling = keyView === 'roll'
    const description = rolling
        ? 'This will generate a new key. The old key will immediately stop working.'
        : 'This key will immediately stop working. This action cannot be undone.'
    return (
        <div className="space-y-4">
            <p>{description}</p>
            {rolling && (
                <div className="space-y-2">
                    <label htmlFor="service-account-roll-expiration">New key expires</label>
                    <LemonSelect
                        id="service-account-roll-expiration"
                        value={rollExpiration}
                        options={EXPIRATION_PRESETS}
                        onChange={setRollExpiration}
                        disabledReason={isKeySubmitting ? 'Rolling API key' : undefined}
                    />
                </div>
            )}
            {keyWriteError && <LemonBanner type="error">{keyWriteError}</LemonBanner>}
        </div>
    )
}
