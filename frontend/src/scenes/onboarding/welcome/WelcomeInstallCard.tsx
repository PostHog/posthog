import { useActions, useValues } from 'kea'

import * as workmaxxingPng from '@posthog/brand/hoggies/png/workmaxxing'
import { IconCheckCircle, IconCopy, IconExternal, IconGlobe, IconTerminal } from '@posthog/icons'
import { LemonButton, LemonCard, Spinner } from '@posthog/lemon-ui'

import { pngHoggie } from 'lib/brand/hoggies'
import { urls } from 'scenes/urls'

import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'

const LaptopHog = pngHoggie(workmaxxingPng)

const SITE_BUILDER_DOCS_URL = 'https://posthog.com/docs/services'

function OptionLabel({ title, description }: { title: string; description: string }): JSX.Element {
    return (
        <span className="flex min-w-0 flex-col py-0.5 text-left">
            <span className="font-semibold">{title}</span>
            <span className="whitespace-normal text-xs font-normal text-secondary">{description}</span>
        </span>
    )
}

export function WelcomeInstallCard(): JSX.Element {
    const { connectedApp, hasFirstEvent, isCloudOrDev } = useValues(onboardingWelcomeLogic)
    const { copyHogSetupPrompt, reportSiteBuilderGuidesOpened } = useActions(onboardingWelcomeLogic)

    if (hasFirstEvent) {
        return (
            <LemonCard
                hoverEffect={false}
                className="flex min-w-0 flex-col items-start gap-3 p-4"
                data-attr="onboarding-welcome-install-done"
            >
                <div className="flex items-center gap-2">
                    <IconCheckCircle className="size-6 shrink-0 text-success" />
                    <h2 className="m-0 text-lg font-semibold">PostHog is receiving events</h2>
                </div>
                {connectedApp ? (
                    <p className="m-0 text-secondary">{`${connectedApp.name} can now answer questions about your product.`}</p>
                ) : null}
                <LemonButton
                    type={connectedApp ? 'secondary' : 'primary'}
                    to={urls.projectHomepage()}
                    data-attr="onboarding-welcome-explore-data"
                >
                    Explore your data
                </LemonButton>
            </LemonCard>
        )
    }

    return (
        <LemonCard hoverEffect={false} className="flex min-w-0 flex-col gap-3 p-4">
            <div className="flex items-center gap-3">
                <LaptopHog className="size-12 shrink-0" />
                <div>
                    <h2 className="m-0 text-lg font-semibold">Add PostHog to your product</h2>
                    <p className="m-0 text-sm text-secondary">
                        {connectedApp
                            ? `${connectedApp.name} can answer questions about your product once PostHog receives its events.`
                            : 'PostHog shows your data once your product sends its first event.'}
                    </p>
                </div>
            </div>
            <div className="flex flex-col gap-1">
                {isCloudOrDev ? (
                    <LemonButton
                        fullWidth
                        icon={<IconTerminal />}
                        sideIcon={<IconCopy />}
                        onClick={() => copyHogSetupPrompt()}
                        data-attr="onboarding-welcome-hog-setup-copy-prompt"
                    >
                        <OptionLabel
                            title="Set up with your coding agent"
                            description="Copy a prompt to paste into Claude Code, Codex or another coding agent."
                        />
                    </LemonButton>
                ) : null}
                <LemonButton
                    fullWidth
                    icon={<IconGlobe />}
                    sideIcon={<IconExternal />}
                    to={SITE_BUILDER_DOCS_URL}
                    targetBlank
                    onClick={() => reportSiteBuilderGuidesOpened()}
                    data-attr="onboarding-welcome-site-builder-guides"
                >
                    <OptionLabel
                        title="I don't have a codebase"
                        description="Add PostHog to a site built with Webflow, WordPress, Framer or another website builder."
                    />
                </LemonButton>
            </div>
            <div className="flex items-center gap-2 border-t border-primary pt-3 text-sm text-secondary">
                <Spinner />
                <span>Listening for your first event. This page updates when it arrives.</span>
            </div>
        </LemonCard>
    )
}
