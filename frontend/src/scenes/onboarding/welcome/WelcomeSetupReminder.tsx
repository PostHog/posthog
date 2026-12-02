import { useActions } from 'kea'

import * as workmaxxingPng from '@posthog/brand/hoggies/png/workmaxxing'
import { IconCopy } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { pngHoggie } from 'lib/brand/hoggies'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'

import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'

const LaptopHog = pngHoggie(workmaxxingPng)

export function WelcomeSetupReminder(): JSX.Element {
    const { copyHogSetupPrompt, reportSetupReminderShown } = useActions(onboardingWelcomeLogic)

    useOnMountEffect(() => {
        reportSetupReminderShown()
    })

    return (
        <div
            className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded border border-primary bg-surface-primary px-3 py-2"
            data-attr="onboarding-welcome-hog-setup"
        >
            <LaptopHog className="size-8 shrink-0" />
            <div className="flex-1 font-semibold">Set up PostHog with your coding agent</div>
            <LemonButton
                type="primary"
                size="small"
                icon={<IconCopy />}
                onClick={() => copyHogSetupPrompt()}
                data-attr="onboarding-welcome-hog-setup-copy-prompt"
            >
                Copy setup prompt
            </LemonButton>
        </div>
    )
}
