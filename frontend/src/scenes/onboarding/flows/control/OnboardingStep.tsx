import { useActions, useValues } from 'kea'
import { useContext, useEffect, useState } from 'react'

import { IconArrowLeft, IconArrowRight } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { supportLogic } from 'lib/components/Support/supportLogic'
import {
    reportOnboardingStepCompleted,
    reportOnboardingStepSkipped,
} from 'scenes/onboarding/flows/control/onboardingUsage'

import { OnboardingStepKey } from '~/types'

import { stepKeyToTitle } from './onboardingFlowUtils'
import { onboardingLogic } from './onboardingLogic'
import { OnboardingStepFooterStartContext } from './OnboardingStepFooterStartContext'

export const OnboardingStep = ({
    stepKey,
    title,
    subtitle,
    children,
    showContinue = true,
    showSkip = false,
    showHelpButton = false,
    onSkip,
    onContinue,
    continueText,
    continueDisabledReason,
    hideHeader,
    hideTitle = false,
    actions,
}: {
    stepKey: OnboardingStepKey
    title: string
    subtitle?: string
    children: React.ReactNode
    showContinue?: boolean
    showSkip?: boolean
    showHelpButton?: boolean
    onSkip?: () => void
    onContinue?: () => void
    continueText?: string
    continueDisabledReason?: string
    hideHeader?: boolean
    /** Hide just the <h1> title (keeps breadcrumbs and the actions slot). */
    hideTitle?: boolean
    actions?: JSX.Element
}): JSX.Element => {
    const { hasNextStep, currentStepProductKey, isCompleting } = useValues(onboardingLogic)

    const { completeOnboarding, goToNextStep, goToPreviousStep } = useActions(onboardingLogic)
    const { openSupportForm } = useActions(supportLogic)
    const footerStart = useContext(OnboardingStepFooterStartContext)

    const advance: () => void = !hasNextStep ? completeOnboarding : goToNextStep

    // advance() kicks off an async URL change that produces no immediate DOM mutation near the button, so without
    // this posthog-js flags the click as a dead click. Setting a pending state gives instant visual feedback.
    const [pendingAdvance, setPendingAdvance] = useState<'skip' | 'continue' | null>(null)

    // On the happy path the component unmounts as soon as navigation happens. If advance() fails or navigation is
    // blocked, this safety net clears the pending state so the buttons don't stay stuck loading/disabled forever.
    useEffect(() => {
        if (!pendingAdvance) {
            return
        }
        const timeout = setTimeout(() => setPendingAdvance(null), 5000)
        return () => clearTimeout(timeout)
    }, [pendingAdvance])

    const skip = (): void => {
        setPendingAdvance('skip')
        reportOnboardingStepSkipped(stepKey, currentStepProductKey ?? undefined)
        onSkip?.()
        advance()
    }

    const next = (): void => {
        setPendingAdvance('continue')
        reportOnboardingStepCompleted(stepKey, currentStepProductKey ?? undefined)
        onContinue?.()
        advance()
    }

    return (
        <div className="w-full px-4 sm:px-2">
            {!hideHeader && (!hideTitle || actions) && (
                <div className="mb-4 flex flex-wrap items-center justify-between gap-2 text-secondary">
                    {!hideTitle && <h1 className="m-0 font-bold">{title || stepKeyToTitle(stepKey)}</h1>}
                    {actions && <div className="flex min-w-0 flex-wrap gap-2">{actions}</div>}
                </div>
            )}
            {subtitle && <p>{subtitle}</p>}
            {children}
            <div className="mt-6 flex flex-wrap items-center justify-end gap-2">
                <div className="mr-auto flex flex-wrap items-center gap-2">
                    <LemonButton
                        type="secondary"
                        icon={<IconArrowLeft />}
                        onClick={goToPreviousStep}
                        disabled={!!pendingAdvance || isCompleting}
                        data-attr="onboarding-back"
                    >
                        Back
                    </LemonButton>
                    {footerStart}
                </div>
                {showHelpButton && (
                    <LemonButton type="secondary" onClick={() => openSupportForm({ kind: 'support' })}>
                        Need help?
                    </LemonButton>
                )}
                {showSkip && (
                    <LemonButton
                        type="secondary"
                        onClick={skip}
                        loading={pendingAdvance === 'skip'}
                        disabledReason={pendingAdvance === 'continue' || isCompleting ? 'Completing…' : undefined}
                        data-attr="onboarding-skip-button"
                    >
                        Skip {!hasNextStep ? 'and finish' : 'for now'}
                    </LemonButton>
                )}
                {showContinue && (
                    <LemonButton
                        type="primary"
                        status="alt"
                        data-attr="onboarding-continue"
                        onClick={next}
                        loading={pendingAdvance === 'continue' || isCompleting}
                        sideIcon={hasNextStep ? <IconArrowRight /> : null}
                        disabledReason={pendingAdvance === 'skip' ? 'Completing…' : continueDisabledReason}
                    >
                        {continueText ? continueText : !hasNextStep ? 'Finish' : 'Next'}
                    </LemonButton>
                )}
            </div>
        </div>
    )
}
