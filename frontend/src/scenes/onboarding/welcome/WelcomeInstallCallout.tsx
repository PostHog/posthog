import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'
import { WelcomeHogSetupCallout } from './WelcomeHogSetupCallout'
import { WelcomeWizardCallout } from './WelcomeWizardCallout'

export function WelcomeInstallCallout(): JSX.Element | null {
    const { installOption, installVariant } = useValues(onboardingWelcomeLogic)
    const { reportInstallShown } = useActions(onboardingWelcomeLogic)

    useEffect(() => {
        if (installOption) {
            reportInstallShown()
        }
    }, [installOption, installVariant, reportInstallShown])

    if (installOption === 'hog-setup') {
        return <WelcomeHogSetupCallout />
    }
    return installOption === 'wizard' ? <WelcomeWizardCallout /> : null
}
