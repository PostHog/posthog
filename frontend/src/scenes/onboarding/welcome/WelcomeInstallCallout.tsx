import { useActions, useValues } from 'kea'

import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'

import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'
import { WelcomeHogSetupCallout } from './WelcomeHogSetupCallout'
import { WelcomeWizardCallout } from './WelcomeWizardCallout'

export function WelcomeInstallCallout(): JSX.Element | null {
    const { installOption } = useValues(onboardingWelcomeLogic)
    const { reportInstallShown } = useActions(onboardingWelcomeLogic)

    useOnMountEffect(() => {
        reportInstallShown()
    })

    if (installOption === 'hog-setup') {
        return <WelcomeHogSetupCallout />
    }
    return installOption === 'wizard' ? <WelcomeWizardCallout /> : null
}
