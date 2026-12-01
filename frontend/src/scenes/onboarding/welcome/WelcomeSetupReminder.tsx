import { useActions } from 'kea'

import * as workmaxxingPng from '@posthog/brand/hoggies/png/workmaxxing'
import { IconCopy } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { pngHoggie } from 'lib/brand/hoggies'
import { CommandBlock } from 'lib/components/CommandBlock/CommandBlock'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'

import { HOG_SETUP_COMMAND } from './hogSetupCommand'
import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'

const LaptopHog = pngHoggie(workmaxxingPng)

export function WelcomeSetupReminder(): JSX.Element {
    const { copyHogSetupPrompt, reportInstallCopied, reportSetupReminderShown } = useActions(onboardingWelcomeLogic)

    useOnMountEffect(() => {
        reportSetupReminderShown()
    })

    return (
        <div
            className="flex flex-wrap items-start gap-x-4 gap-y-2 rounded border border-primary bg-surface-primary px-3 py-2"
            data-attr="onboarding-welcome-hog-setup"
        >
            <LaptopHog className="size-10 shrink-0" />
            <div className="flex min-w-60 flex-1 flex-col gap-2">
                <div>
                    <div className="font-semibold">Set up PostHog with your coding agent</div>
                    <div className="text-xs text-secondary">
                        Paste the prompt into Claude Code, Cursor or another coding agent. It sets up PostHog with hog,
                        PostHog's command line, and checks that events arrive.
                    </div>
                </div>
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <LemonButton
                        type="primary"
                        size="small"
                        icon={<IconCopy />}
                        onClick={() => copyHogSetupPrompt()}
                        data-attr="onboarding-welcome-hog-setup-copy-prompt"
                    >
                        Copy prompt for your agent
                    </LemonButton>
                    <span className="text-xs text-secondary">
                        or run this in your app's folder and follow its steps
                    </span>
                    <CommandBlock
                        command={HOG_SETUP_COMMAND}
                        copyLabel="hog setup command"
                        ariaLabel="Copy hog setup command"
                        size="sm"
                        onCopy={() => reportInstallCopied('hog_command')}
                    />
                </div>
            </div>
        </div>
    )
}
