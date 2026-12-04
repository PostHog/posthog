import { useActions, useMountedLogic, useValues } from 'kea'
import { useEffect, useRef } from 'react'

import { IconArrowLeft, IconArrowRight } from '@posthog/icons'
import { Button, Separator, cn } from '@posthog/quill'

import { Logo } from 'lib/brand'
import {
    NEW01_CHAPTERS,
    NEW01_CHAPTER_LABELS,
    New01Chapter,
    New01OnboardingScope,
} from 'lib/utils/new01OnboardingProgress'
import { urls } from 'scenes/urls'

import { IconTodayAnalytics } from '~/layout/today/rail-icons/IconTodayAnalytics'
import { IconTodayAutomate } from '~/layout/today/rail-icons/IconTodayAutomate'
import { IconTodayData } from '~/layout/today/rail-icons/IconTodayData'
import { IconTodayMonitor } from '~/layout/today/rail-icons/IconTodayMonitor'
import { IconTodayPeople } from '~/layout/today/rail-icons/IconTodayPeople'
import { IconTodayRelease } from '~/layout/today/rail-icons/IconTodayRelease'

import { onboardingWizardRunLogic } from 'products/wizard/frontend/views/onboarding/onboardingWizardRunLogic'

import { New01AnalyticsChapter } from './New01AnalyticsChapter'
import { New01AutomateChapter } from './New01AutomateChapter'
import { New01DataChapter } from './New01DataChapter'
import { New01MonitorChapter } from './New01MonitorChapter'
import { new01OnboardingLogic } from './new01OnboardingLogic'
import { New01PeopleChapter } from './New01PeopleChapter'
import { New01ReleaseChapter } from './New01ReleaseChapter'
import { new01SetupLogic } from './new01SetupLogic'
import { New01WizardActivity } from './New01WizardActivity'

const chapterIcons = {
    analytics: IconTodayAnalytics,
    people: IconTodayPeople,
    release: IconTodayRelease,
    monitor: IconTodayMonitor,
    automate: IconTodayAutomate,
    data: IconTodayData,
}

const descriptions: Record<New01Chapter, string> = {
    analytics: 'Understand how people use your product. Start by sending events from your app.',
    people: 'Connect events to the people who trigger them.',
    release: 'Set project defaults for feature rollouts and experiments.',
    monitor: 'Find errors and understand what happened in your app.',
    automate: 'Prepare PostHog to respond when something happens in your product.',
    data: 'Bring your sources together and see what has arrived.',
}

export function New01OnboardingFlow(scope: New01OnboardingScope): JSX.Element {
    const logic = new01OnboardingLogic(scope)
    const { currentChapter, chapterStatuses, hasPreviousChapter, isLastChapter } = useValues(logic)
    const { setChapter, goBack, continueChapter, skipChapter, leaveOnboarding } = useActions(logic)
    useMountedLogic(new01SetupLogic({ teamId: scope.teamId }))
    useMountedLogic(
        onboardingWizardRunLogic({ projectId: String(scope.teamId), userId: scope.userId, reuseActiveRun: true })
    )
    const container = useRef<HTMLDivElement>(null)
    const heading = useRef<HTMLHeadingElement>(null)
    useEffect(() => {
        container.current
            ?.querySelector('[aria-current="step"]')
            ?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
        heading.current?.focus({ preventScroll: true })
    }, [currentChapter])
    const installerReturnUrl = `/project/${scope.teamId}${urls.onboarding()}?chapter=analytics`

    return (
        <div ref={container} className="space-y-6" data-attr="new-01-onboarding">
            <div className="flex items-center justify-between gap-4">
                <Logo size="xs" />
                <Button variant="default" size="sm" onClick={leaveOnboarding} data-attr="new-01-leave">
                    Skip onboarding
                </Button>
            </div>
            <nav aria-label="Onboarding progress">
                <ol className="m-0 flex list-none overflow-x-auto p-0 pb-2">
                    {NEW01_CHAPTERS.map((chapter, index) => {
                        const Icon = chapterIcons[chapter]
                        const current = chapter === currentChapter
                        const status = chapterStatuses[chapter]
                        const previousReviewed = chapterStatuses[NEW01_CHAPTERS[index - 1]] === 'reviewed'
                        return (
                            <li key={chapter} className="relative min-w-24 flex-1 shrink-0">
                                {index > 0 && (
                                    <span
                                        aria-hidden
                                        className={cn(
                                            'absolute top-6 right-full w-[calc(100%-2.5rem)] border-t',
                                            previousReviewed ? 'border-[var(--primary)]' : 'border-border'
                                        )}
                                    />
                                )}
                                <Button
                                    variant="default"
                                    className="relative h-auto w-full flex-col items-start gap-2 bg-transparent px-0 py-1 hover:bg-transparent"
                                    aria-current={current ? 'step' : undefined}
                                    aria-label={`${index + 1}. ${NEW01_CHAPTER_LABELS[chapter]}${status === 'reviewed' ? ', reviewed' : status === 'skipped' ? ', skipped' : ''}`}
                                    data-attr={`new-01-chapter-${chapter}`}
                                    onClick={() => setChapter(chapter)}
                                >
                                    <span
                                        aria-hidden
                                        className={cn(
                                            'relative grid size-10 place-items-center rounded-full border [&>svg]:size-5',
                                            current
                                                ? 'border-transparent bg-primary text-primary-foreground shadow-sm'
                                                : 'border-border bg-background text-muted-foreground',
                                            status === 'reviewed' &&
                                                !current &&
                                                'border-[var(--primary)] bg-card text-foreground',
                                            status === 'skipped' && !current && 'border-dashed'
                                        )}
                                    >
                                        <Icon />
                                    </span>
                                    <span className={current ? 'font-semibold' : 'text-muted-foreground'}>
                                        {NEW01_CHAPTER_LABELS[chapter]}
                                    </span>
                                </Button>
                            </li>
                        )
                    })}
                </ol>
            </nav>
            <Separator />
            <div className="min-w-0 space-y-6 pt-2">
                <header>
                    <div className="flex flex-wrap gap-3 justify-between items-center mb-3">
                        <h1 ref={heading} tabIndex={-1} className="text-2xl m-0" data-attr="new-01-chapter-title">
                            {NEW01_CHAPTER_LABELS[currentChapter]}
                        </h1>
                    </div>
                    <p className="text-secondary m-0">{descriptions[currentChapter]}</p>
                </header>
                <section aria-label={`${NEW01_CHAPTER_LABELS[currentChapter]} setup`}>
                    {currentChapter === 'analytics' && (
                        <New01AnalyticsChapter
                            teamId={scope.teamId}
                            userId={scope.userId}
                            returnUrl={installerReturnUrl}
                        />
                    )}
                    {currentChapter === 'people' && <New01PeopleChapter />}
                    {currentChapter === 'release' && <New01ReleaseChapter />}
                    {currentChapter === 'monitor' && <New01MonitorChapter />}
                    {currentChapter === 'automate' && <New01AutomateChapter />}
                    {currentChapter === 'data' && <New01DataChapter />}
                </section>
                {currentChapter !== 'analytics' && (
                    <New01WizardActivity projectId={String(scope.teamId)} userId={scope.userId} />
                )}
                <footer className="flex flex-wrap justify-between gap-3 border-t border-border pt-6">
                    <Button
                        variant="outline"
                        onClick={goBack}
                        disabledReason={!hasPreviousChapter ? 'This is the first chapter' : undefined}
                        data-attr="new-01-back"
                    >
                        <IconArrowLeft />
                        Back
                    </Button>
                    <div className="flex flex-wrap gap-2">
                        <Button variant="default" onClick={skipChapter} data-attr="new-01-skip">
                            Skip
                        </Button>
                        <Button variant="primary" onClick={continueChapter} data-attr="new-01-continue">
                            {isLastChapter ? 'Finish' : 'Continue'}
                            <IconArrowRight />
                        </Button>
                    </div>
                </footer>
            </div>
        </div>
    )
}
