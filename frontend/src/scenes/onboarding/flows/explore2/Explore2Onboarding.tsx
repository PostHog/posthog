import '../explore/ExploreOnboarding.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useRef } from 'react'
import { annotate } from 'rough-notation'

import { IconArrowLeft, IconArrowRight, IconCheck } from '@posthog/icons'
import { Button, Heading, Highlight, Text, TooltipProvider, cn } from '@posthog/quill'

import { Logo } from 'lib/brand'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'

import { ControlOnboarding } from '../control/ControlOnboarding'
import { onboardingExitLogic } from '../control/exit/onboardingExitLogic'
import { OnboardingExitModal } from '../control/exit/OnboardingExitModal'
import { EXPLORE_LANDING_AREAS } from '../explore/exploreCatalog'
import { exploreOnboardingLogic } from '../explore/exploreOnboardingLogic'
import { Explore2SceneCanvas, type Explore2SceneKind } from './Explore2SceneCanvas'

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

export function Explore2Onboarding(): JSX.Element {
    const { location } = useValues(router)

    // Keep per-product deep links (such as in-app "Set up X" links) routed to the install flow.
    if (isProductDeepLink(location.pathname)) {
        return <ControlOnboarding />
    }

    return <Explore2UniverseStage />
}

function Explore2UniverseStage(): JSX.Element {
    const { chapter, isFirstStep, isLandingStep, selectedArea, selectedAreaId, isCompleting } =
        useValues(exploreOnboardingLogic)
    const { nextStep, previousStep, selectArea, completeExploreOnboarding } = useActions(exploreOnboardingLogic)
    const { openExitModal } = useActions(onboardingExitLogic)

    const activeScene: Explore2SceneKind = !isLandingStep && chapter ? chapter.visual : 'landing'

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
                className="relative min-h-screen w-full bg-background text-foreground flex flex-col justify-between overflow-hidden"
            >
                <Explore2SceneCanvas scene={activeScene} />

                <header className="relative z-10 w-full max-w-5xl mx-auto px-6 sm:px-10 py-6 flex items-center justify-between gap-4">
                    <Logo size="sm" />
                    <Button variant="outline" size="sm" onClick={openExitModal} data-attr="explore2-header-handoff">
                        Hand off setup
                    </Button>
                </header>

                {!isLandingStep && chapter ? (
                    <main className="relative z-10 mt-auto w-full bg-gradient-to-t from-background via-background/90 to-transparent pt-16 pb-16 sm:pb-24 px-6 sm:px-10">
                        <div className="w-full max-w-4xl mx-auto flex flex-col sm:flex-row sm:items-end justify-between gap-6">
                            <div key={chapter.id} className="ExploreStageEnter max-w-xl flex flex-col gap-2.5">
                                <Heading
                                    size="2xl"
                                    render={<h1 className="m-0 text-3xl sm:text-4xl font-bold tracking-tight" />}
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
                                    render={<p className="m-0 text-base sm:text-lg leading-relaxed" />}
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

                            <div className="flex flex-wrap items-center gap-2 shrink-0">
                                {!isFirstStep && (
                                    <Button
                                        variant="outline"
                                        size="lg"
                                        onClick={previousStep}
                                        data-attr="explore2-story-back"
                                    >
                                        <IconArrowLeft />
                                        Back
                                    </Button>
                                )}
                                <Button
                                    variant="outline"
                                    size="lg"
                                    loading={isCompleting}
                                    onClick={() => completeExploreOnboarding({ skipped: true })}
                                    data-attr="explore2-story-skip"
                                >
                                    Skip
                                </Button>
                                <Button
                                    variant="primary"
                                    size="lg"
                                    onClick={nextStep}
                                    data-attr="explore2-story-continue"
                                >
                                    Continue
                                    <IconArrowRight />
                                </Button>
                            </div>
                        </div>
                    </main>
                ) : (
                    <main className="relative z-10 my-auto w-full max-w-2xl mx-auto px-6 py-10">
                        <div className="ExploreStageEnter flex flex-col gap-6">
                            <div className="flex flex-col gap-2">
                                <Heading
                                    size="2xl"
                                    render={<h1 className="m-0 text-3xl sm:text-4xl font-bold tracking-tight" />}
                                >
                                    <span>Where do you want to </span>
                                    <Highlight color="orange" animate>
                                        start
                                    </Highlight>
                                    <span>?</span>
                                </Heading>
                                <Text size="base" variant="muted" render={<p className="m-0 text-base sm:text-lg" />}>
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
                                            data-attr={`explore2-area-${area.id}`}
                                            className={cn(
                                                'flex flex-col gap-1.5 rounded-lg border p-4 text-left transition-colors cursor-pointer bg-background/85 backdrop-blur-sm',
                                                active
                                                    ? 'border-primary bg-primary/10'
                                                    : 'border-border hover:bg-muted/50'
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
                                    data-attr="explore2-story-back"
                                >
                                    <IconArrowLeft />
                                    Back
                                </Button>
                                <Button
                                    variant="primary"
                                    size="lg"
                                    loading={isCompleting}
                                    onClick={() => completeExploreOnboarding()}
                                    data-attr="explore2-story-finish"
                                >
                                    <span>Open </span>
                                    <span>{selectedArea.label}</span>
                                    <IconArrowRight />
                                </Button>
                            </div>
                        </div>
                    </main>
                )}
            </div>

            <OnboardingExitModal />
        </TooltipProvider>
    )
}
