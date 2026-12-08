import { useActions, useValues } from 'kea'

import { IconCopy } from '@posthog/icons'
import { LemonButton, LemonCard } from '@posthog/lemon-ui'

import { onboardingWelcomeLogic, type WelcomeQuestionKey } from './onboardingWelcomeLogic'

const QUESTIONS: { key: WelcomeQuestionKey; question: string }[] = [
    { key: 'top_pages', question: 'Which pages get the most views?' },
    { key: 'signup_drop_off', question: 'Where do people drop off in my signup flow?' },
    { key: 'returning_visitors', question: 'How many people came back after their first visit?' },
]

export function WelcomeAskCard({ appName }: { appName: string }): JSX.Element {
    const { hasFirstEvent } = useValues(onboardingWelcomeLogic)
    const { copyQuestion } = useActions(onboardingWelcomeLogic)

    return (
        <LemonCard hoverEffect={false} className="flex min-w-0 flex-col gap-3 p-4" data-attr="onboarding-welcome-ask">
            <div>
                <h2 className="m-0 text-lg font-semibold">{`Ask ${appName} about your data`}</h2>
                <p className="m-0 text-sm text-secondary">
                    {hasFirstEvent
                        ? `Copy a question and paste it into ${appName}.`
                        : `Once your first event arrives, copy a question and paste it into ${appName}.`}
                </p>
            </div>
            <div className="flex flex-col gap-2">
                {QUESTIONS.map(({ key, question }) => (
                    <LemonButton
                        key={key}
                        type="secondary"
                        fullWidth
                        sideIcon={<IconCopy />}
                        onClick={() => copyQuestion(key, question)}
                        disabledReason={hasFirstEvent ? undefined : 'Available once your first event arrives'}
                        data-attr={`onboarding-welcome-question-${key}`}
                    >
                        <span className="whitespace-normal text-left font-normal">{question}</span>
                    </LemonButton>
                ))}
            </div>
        </LemonCard>
    )
}
