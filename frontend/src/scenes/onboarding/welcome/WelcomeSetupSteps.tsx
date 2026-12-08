import clsx from 'clsx'
import { useValues } from 'kea'

import { IconCheckCircle } from '@posthog/icons'

import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'

type StepState = 'done' | 'current' | 'next'

export function WelcomeSetupSteps(): JSX.Element {
    const { connectedApp, hasFirstEvent } = useValues(onboardingWelcomeLogic)

    const steps: { title: string; state: StepState }[] = [
        { title: connectedApp ? `Connect ${connectedApp.name}` : 'Create your account', state: 'done' },
        { title: 'Add PostHog to your product', state: hasFirstEvent ? 'done' : 'current' },
        {
            title: connectedApp ? `Ask ${connectedApp.name} about your data` : 'Explore your data',
            state: hasFirstEvent ? 'current' : 'next',
        },
    ]

    return (
        <ol className="m-0 grid list-none grid-cols-1 gap-2 p-0 @min-[32rem]/main-content:grid-cols-3">
            {steps.map(({ title, state }, index) => (
                <li
                    key={title}
                    className={clsx(
                        'flex items-center gap-2 rounded border px-3 py-2',
                        state === 'current' ? 'border-accent bg-surface-primary' : 'border-primary'
                    )}
                    aria-current={state === 'current' ? 'step' : undefined}
                >
                    {state === 'done' ? (
                        <IconCheckCircle className="size-5 shrink-0 text-success" aria-label="Done" />
                    ) : (
                        <span
                            className={clsx(
                                'flex size-5 shrink-0 items-center justify-center rounded-full text-xs font-semibold',
                                state === 'current'
                                    ? 'bg-accent text-primary-inverse'
                                    : 'bg-fill-secondary text-secondary'
                            )}
                        >
                            {index + 1}
                        </span>
                    )}
                    <span className={state === 'next' ? 'text-secondary' : 'font-semibold'}>{title}</span>
                </li>
            ))}
        </ol>
    )
}
