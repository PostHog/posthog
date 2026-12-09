import './ExploreOnboarding.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useRef } from 'react'
import { annotate } from 'rough-notation'

import { IconArrowLeft, IconArrowRight, IconCheck } from '@posthog/icons'
import { Button, Card, Heading, Highlight, Separator, Text, TooltipProvider, cn } from '@posthog/quill'

import { Logo } from 'lib/brand'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'

import { ControlOnboarding } from '../control/ControlOnboarding'
import { onboardingExitLogic } from '../control/exit/onboardingExitLogic'
import { OnboardingExitModal } from '../control/exit/OnboardingExitModal'
import { ExploreBackdropCanvas } from './ExploreBackdropCanvas'
import { EXPLORE_LANDING_AREAS } from './exploreCatalog'
import { ExploreChapterVisual } from './ExploreChapterVisual'
import { exploreOnboardingLogic } from './exploreOnboardingLogic'

function isProductDeepLink(pathname: string): boolean {
    const cleanPath = removeProjectIdIfPresent(pathname).replace(/\/+$/, '')
    return /^\/onboarding\/[^/]+$/.test(cleanPath)
}

function SquiggleUnderline({ children }: { children: string }): JSX.Element {
    const spanRef = useRef<HTMLSpanElement | null>(null)

    useEffect(() => {
        const el = spanRef.current
        if (!el) {
            return
        }
        const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches
        const color = getComputedStyle(el).color || 'currentColor'
        const annotation = annotate(el, {
            type: 'underline',
            color,
            strokeWidth: 1.5,
            padding: 1,
            iterations: 2,
            multiline: true,
            animate: !reducedMotion,
            animationDuration: 550,
        })
        const timer = window.setTimeout(() => annotation.show(), reducedMotion ? 0 : 280)
        return () => {
            window.clearTimeout(timer)
            annotation.remove()
        }
    }, [children])

    return (
        <span ref={spanRef} className="font-medium text-foreground">
            {children}
        </span>
    )
}

export function ExploreOnboarding(): JSX.Element {
    const { location } = useValues(router)

    // Keep per-product deep links (such as in-app "Set up X" links) routed to the install flow.
    if (isProductDeepLink(location.pathname)) {
        return <ControlOnboarding />
    }

    return <ExploreStoryCard />
}

function ExploreStoryCard(): JSX.Element {
    const { chapter, stepIndex, isFirstStep, isLandingStep, selectedArea, selectedAreaId, isCompleting } =
        useValues(exploreOnboardingLogic)
    const { nextStep, previousStep, selectArea, completeExploreOnboarding } = useActions(exploreOnboardingLogic)
    const { openExitModal } = useActions(onboardingExitLogic)

    useEffect(() => {
        const onKeyDown = (event: KeyboardEvent): void => {
            const target = event.target as HTMLElement | null
            if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) {
                return
            }
            if (event.key === 'ArrowRight' || event.key === 'Enter') {
                if (!isLandingStep) {
                    nextStep()
                }
            } else if (event.key === 'ArrowLeft' && !isFirstStep) {
                previousStep()
            }
        }
        window.addEventListener('keydown', onKeyDown)
        return () => window.removeEventListener('keydown', onKeyDown)
    }, [isFirstStep, isLandingStep, nextStep, previousStep])

    return (
        <TooltipProvider>
            <div
                data-quill
                className="relative min-h-screen w-full bg-background text-foreground flex flex-col items-center justify-between p-4 sm:p-8 overflow-hidden"
            >
                <ExploreBackdropCanvas stepIndex={stepIndex} />

                <header className="relative z-10 w-full max-w-4xl flex items-center justify-between gap-4">
                    <Logo size="sm" />
                    <Button variant="outline" size="sm" onClick={openExitModal} data-attr="explore-header-handoff">
                        Hand off setup
                    </Button>
                </header>

                <main className="relative z-10 w-full max-w-2xl my-auto py-8">
                    <Card
                        flush
                        className="gap-0 p-0 overflow-hidden border border-border shadow-lg bg-card text-foreground"
                    >
                        {!isLandingStep && chapter ? (
                            <>
                                <div className="bg-muted/30">
                                    <ExploreChapterVisual kind={chapter.visual} />
                                </div>

                                <Separator />

                                <div className="p-7 sm:p-8 flex flex-col gap-6">
                                    <div key={chapter.id} className="ExploreStageEnter flex flex-col gap-3">
                                        <Heading
                                            size="2xl"
                                            render={
                                                <h1 className="m-0 text-2xl sm:text-3xl font-bold tracking-tight" />
                                            }
                                        >
                                            <span>{chapter.titlePrefix}</span>
                                            <Highlight color={chapter.titleHighlightColor} animate>
                                                {chapter.titleHighlight}
                                            </Highlight>
                                            {chapter.titleSuffix && <span>{chapter.titleSuffix}</span>}
                                        </Heading>
                                        <Text
                                            size="base"
                                            variant="muted"
                                            render={<p className="m-0 text-base leading-relaxed" />}
                                        >
                                            <span>{chapter.bodyBefore}</span>
                                            <Highlight color={chapter.bodyHighlightColor} animate delay={180}>
                                                {chapter.bodyHighlight}
                                            </Highlight>
                                            <span>{chapter.bodyMiddle}</span>
                                            <SquiggleUnderline>{chapter.bodySquiggle}</SquiggleUnderline>
                                            <span>{chapter.bodyAfter}</span>
                                        </Text>
                                    </div>

                                    <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                                        <div>
                                            {!isFirstStep && (
                                                <Button
                                                    variant="outline"
                                                    size="lg"
                                                    onClick={previousStep}
                                                    data-attr="explore-story-back"
                                                >
                                                    <IconArrowLeft />
                                                    Back
                                                </Button>
                                            )}
                                        </div>
                                        <div className="flex flex-wrap items-center gap-2">
                                            <Button
                                                variant="outline"
                                                size="lg"
                                                loading={isCompleting}
                                                onClick={() => completeExploreOnboarding({ skipped: true })}
                                                data-attr="explore-story-skip"
                                            >
                                                Skip
                                            </Button>
                                            <Button
                                                variant="primary"
                                                size="lg"
                                                onClick={nextStep}
                                                data-attr="explore-story-continue"
                                            >
                                                Continue
                                                <IconArrowRight />
                                            </Button>
                                        </div>
                                    </div>
                                </div>
                            </>
                        ) : (
                            <div className="ExploreStageEnter p-7 sm:p-8 flex flex-col gap-6">
                                <div className="flex flex-col gap-2">
                                    <Heading
                                        size="2xl"
                                        render={<h1 className="m-0 text-2xl sm:text-3xl font-bold tracking-tight" />}
                                    >
                                        <span>Where do you want to </span>
                                        <Highlight color="orange" animate>
                                            start
                                        </Highlight>
                                        <span>?</span>
                                    </Heading>
                                    <Text size="base" variant="muted" render={<p className="m-0 text-base" />}>
                                        Pick an area to open first. Every other tool stays ready in your sidebar.
                                    </Text>
                                </div>

                                <div
                                    className="grid grid-cols-1 sm:grid-cols-2 gap-3"
                                    role="radiogroup"
                                    aria-label="Starting area"
                                >
                                    {EXPLORE_LANDING_AREAS.map((area) => {
                                        const active = area.id === selectedAreaId
                                        return (
                                            <button
                                                key={area.id}
                                                type="button"
                                                role="radio"
                                                aria-checked={active}
                                                onClick={() => selectArea(area.id)}
                                                data-attr={`explore-area-${area.id}`}
                                                className={cn(
                                                    'flex flex-col gap-1.5 rounded-lg border p-4 text-left transition-colors cursor-pointer bg-card',
                                                    active
                                                        ? 'border-primary bg-primary/10'
                                                        : 'border-border hover:bg-muted/40'
                                                )}
                                            >
                                                <div className="flex items-center justify-between gap-2">
                                                    <Text size="sm" weight="semibold" render={<span />}>
                                                        {area.label}
                                                    </Text>
                                                    {active && <IconCheck className="size-4 text-primary shrink-0" />}
                                                </div>
                                                <Text size="xs" variant="muted" render={<span />}>
                                                    {area.summary}
                                                </Text>
                                            </button>
                                        )
                                    })}
                                </div>

                                <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                                    <Button
                                        variant="outline"
                                        size="lg"
                                        onClick={previousStep}
                                        data-attr="explore-story-back"
                                    >
                                        <IconArrowLeft />
                                        Back
                                    </Button>
                                    <Button
                                        variant="primary"
                                        size="lg"
                                        loading={isCompleting}
                                        onClick={() => completeExploreOnboarding()}
                                        data-attr="explore-story-finish"
                                    >
                                        <span>Open </span>
                                        <span>{selectedArea.label}</span>
                                        <IconArrowRight />
                                    </Button>
                                </div>
                            </div>
                        )}
                    </Card>
                </main>

                <div className="h-4" aria-hidden="true" />
            </div>

            <OnboardingExitModal />
        </TooltipProvider>
    )
}
