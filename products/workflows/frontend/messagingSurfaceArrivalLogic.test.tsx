import '@testing-library/jest-dom'

import { act, cleanup, render, screen } from '@testing-library/react'
import { useValues } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
import { Suspense } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { MESSAGING_NAV_TAB_KEYS, MessagingNavTabKey } from './messagingTabs'
import { useMessagingSurfaceArrival } from './useMessagingSurfaceArrival'

jest.mock('posthog-js')

let workflowsSuspends: Promise<void> | null = null
let transactionalLoads: Promise<void> = Promise.resolve()
let broadcastsLoads: Promise<void> = Promise.resolve()
let insightsLoads: Promise<void> = Promise.resolve()

function BroadcastsScene(): JSX.Element {
    const { location } = useValues(router)
    const lastSegment = location.pathname.split('/').pop() as MessagingNavTabKey | 'calendar'
    const tab =
        lastSegment === 'calendar' || MESSAGING_NAV_TAB_KEYS.includes(lastSegment as MessagingNavTabKey)
            ? lastSegment
            : 'broadcasts'
    useMessagingSurfaceArrival(Scene.Broadcasts, tab)
    return <h1>Broadcasts {tab}</h1>
}

function WorkflowsScene(): JSX.Element {
    if (workflowsSuspends) {
        throw workflowsSuspends
    }
    const { sceneParams } = useValues(sceneLogic)
    const tab = sceneParams.params.tab ?? 'workflows'
    useMessagingSurfaceArrival(Scene.Workflows, tab)
    return <h1>Workflows {tab}</h1>
}

function TransactionalScene(): JSX.Element {
    const showTransactional = useFeatureFlag('WORKFLOWS_TRANSACTIONAL_EMAIL_API')
    useMessagingSurfaceArrival(Scene.Transactional, showTransactional ? 'transactional' : null)
    return showTransactional ? <h1>Transactional</h1> : <h1>Not found</h1>
}

function DashboardsScene(): JSX.Element {
    return <h1>Dashboards</h1>
}

function InsightsScene(): JSX.Element {
    return <h1>Insights</h1>
}

const sceneModule = (component: () => JSX.Element): any => ({ scene: { component, logic: null } })
const scenes: any = {
    [Scene.Broadcasts]: () => broadcastsLoads.then(() => sceneModule(BroadcastsScene)),
    [Scene.Workflows]: () => sceneModule(WorkflowsScene),
    [Scene.Transactional]: () => transactionalLoads.then(() => sceneModule(TransactionalScene)),
    [Scene.Dashboards]: () => sceneModule(DashboardsScene),
    [Scene.SavedInsights]: () => insightsLoads.then(() => sceneModule(InsightsScene)),
}

function ActiveScene(): JSX.Element {
    const { activeExportedScene, activeSceneId } = useValues(sceneLogic)
    const SceneComponent = activeExportedScene?.component
    return SceneComponent ? (
        <Suspense key={activeSceneId} fallback={<p>Loading</p>}>
            <SceneComponent />
        </Suspense>
    ) : (
        <p>Loading</p>
    )
}

type Step = { push: string } | { replace: string; search: Record<string, string> }

async function navigate(step: Step): Promise<void> {
    await act(async () => {
        if ('push' in step) {
            router.actions.push(step.push)
        } else {
            router.actions.replace(step.replace, step.search)
        }
        await expectLogic(sceneLogic).toFinishAllListeners()
    })
}

function arrivals(): Record<string, unknown>[] {
    return jest
        .mocked(posthog.capture)
        .mock.calls.filter(([event]) => event === 'messaging surface viewed')
        .map(([, properties]) => properties as Record<string, unknown>)
}

function arrivedSurfaces(): unknown[] {
    return arrivals().map(({ surface }) => surface)
}

function homeFlagExposures(): unknown[] {
    return jest
        .mocked(posthog.capture)
        .mock.calls.filter(
            ([event, properties]) =>
                event === '$feature_flag_called' && properties?.$feature_flag === FEATURE_FLAGS.EMAIL_MESSAGING_HOME
        )
}

describe('messagingSurfaceArrivalLogic', () => {
    const setFlags = (flags: string[]): void => {
        act(() => {
            featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        })
    }

    const boot = async (persistedFlags: string[]): Promise<void> => {
        window.localStorage.setItem(
            'lib.logic.featureFlagLogic.featureFlags',
            JSON.stringify(Object.fromEntries(persistedFlags.map((flag) => [flag, true])))
        )
        initKeaTests()
        sceneLogic({ scenes }).mount()
        render(<ActiveScene />)
        await navigate({ push: urls.dashboards() })
    }

    beforeEach(async () => {
        jest.mocked(posthog.capture).mockClear()
        workflowsSuspends = null
        transactionalLoads = Promise.resolve()
        broadcastsLoads = Promise.resolve()
        insightsLoads = Promise.resolve()
        await boot([])
    })

    afterEach(() => {
        cleanup()
        jest.useRealTimers()
    })

    it.each<[string, Step[], string[]]>([
        [
            'filter changes, URL replaces and self-navigation stay on the surface',
            [
                { push: urls.broadcasts() },
                { push: `${urls.broadcasts()}?search=welcome` },
                { replace: urls.broadcasts(), search: { search: 'promo' } },
                { push: urls.broadcasts() },
            ],
            ['broadcasts'],
        ],
        [
            'tabs inside setup and inside transactional are one surface',
            [
                { push: urls.broadcasts('channels') },
                { push: urls.broadcasts('opt-outs') },
                { push: urls.transactional() },
                { push: urls.transactional('channels') },
                { push: urls.transactional('webhooks') },
            ],
            ['setup', 'transactional'],
        ],
        [
            'each tab of another kind is its own surface',
            [
                { push: urls.broadcasts() },
                { push: urls.broadcasts('calendar') },
                { push: urls.workflows('library') },
                { push: urls.workflows('templates') },
                { push: urls.workflows('settings') },
            ],
            ['broadcasts', 'calendar', 'templates', 'setup'],
        ],
        [
            'a Broadcasts path the scene does not know as a tab opens the list',
            [{ push: `${urls.broadcasts()}/%63alendar` }],
            ['broadcasts'],
        ],
        [
            'an encoded Workflows tab is the tab the scene shows',
            [
                { push: urls.workflows('calendar') },
                { push: `${urls.workflows()}/%63alendar` },
                { push: urls.workflows('calendar') },
            ],
            ['calendar'],
        ],
        [
            'leaving for a non-messaging scene resets it',
            [{ push: urls.workflows('calendar') }, { push: urls.dashboards() }, { push: urls.workflows('calendar') }],
            ['calendar', 'calendar'],
        ],
        [
            'the list of every workflow is not a messaging surface',
            [
                { push: urls.workflows() },
                { push: `${urls.workflows('workflows')}?type=messaging` },
                { push: urls.workflows('calendar') },
                { push: urls.workflows() },
                { push: urls.workflows('calendar') },
            ],
            ['calendar', 'calendar'],
        ],
    ])('%s', async (_, steps, surfaces) => {
        setFlags([FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API])
        for (const step of steps) {
            await navigate(step)
        }

        expect(arrivedSurfaces()).toEqual(surfaces)
        expect(homeFlagExposures()).toEqual([])
    })

    it.each<[string, boolean, string | null, string[]]>([
        [
            'records one arrival when the next scene loads behind a spinner',
            false,
            null,
            ['broadcasts', 'transactional'],
        ],
        ['records no arrival for a scene left while its spinner shows', false, urls.dashboards(), ['broadcasts']],
        ['records no arrival when flags change while the spinner shows', true, urls.dashboards(), ['broadcasts']],
    ])('%s', async (_, flagsChangeWithSpinner, urlDuringSpinner, surfaces) => {
        setFlags([FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API])
        await navigate({ push: urls.broadcasts() })
        let finishLoading = (): void => {}
        transactionalLoads = new Promise((resolve) => {
            finishLoading = resolve
        })
        jest.useFakeTimers()

        act(() => router.actions.push(urls.transactional()))
        act(() => {
            jest.advanceTimersByTime(500)
            if (flagsChangeWithSpinner) {
                featureFlagLogic.actions.setFeatureFlags(
                    [FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API, FEATURE_FLAGS.EMAIL_MESSAGING_HOME],
                    {
                        [FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API]: true,
                        [FEATURE_FLAGS.EMAIL_MESSAGING_HOME]: true,
                    }
                )
            }
        })
        expect(screen.getByText('Loading')).toBeInTheDocument()
        jest.useRealTimers()
        if (urlDuringSpinner) {
            act(() => router.actions.push(urlDuringSpinner))
        }

        await act(async () => {
            finishLoading()
            await expectLogic(sceneLogic).toFinishAllListeners()
        })
        expect(arrivedSurfaces()).toEqual(surfaces)
    })

    it('records one arrival for the same surface in the next scene behind a spinner', async () => {
        setFlags([])
        await navigate({ push: urls.workflows('calendar') })
        let finishLoading = (): void => {}
        broadcastsLoads = new Promise((resolve) => {
            finishLoading = resolve
        })
        jest.useFakeTimers()

        act(() => router.actions.push(urls.broadcasts('calendar')))
        act(() => jest.advanceTimersByTime(500))
        expect(screen.getByText('Loading')).toBeInTheDocument()
        jest.useRealTimers()

        await act(async () => {
            finishLoading()
            await expectLogic(sceneLogic).toFinishAllListeners()
        })
        expect(screen.getByText('Broadcasts calendar')).toBeInTheDocument()
        expect(arrivedSurfaces()).toEqual(['calendar'])
    })

    it.each<[string, string | null, string[]]>([
        ['records one arrival when the next scene suspends before it mounts', null, ['broadcasts', 'calendar']],
        ['records no arrival for a scene left while it suspends', urls.dashboards(), ['broadcasts']],
    ])('%s', async (_, urlDuringSuspense, surfaces) => {
        setFlags([])
        await navigate({ push: urls.broadcasts() })
        let finishSuspending = (): void => {}
        workflowsSuspends = new Promise((resolve) => {
            finishSuspending = resolve
        })

        await navigate({ push: urls.workflows('calendar') })
        expect(screen.getByText('Loading')).toBeInTheDocument()
        if (urlDuringSuspense) {
            await navigate({ push: urlDuringSuspense })
        }
        await act(async () => {
            workflowsSuspends = null
            finishSuspending()
        })

        expect(arrivedSurfaces()).toEqual(surfaces)
    })

    it.each<[string, string[], Record<string, unknown>[]]>([
        [
            'reports the home flag',
            [FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API, FEATURE_FLAGS.EMAIL_MESSAGING_HOME],
            [{ surface: 'transactional', via: 'legacy', flag_enabled: true }],
        ],
        ['skips transactional when its scene is not found', [], []],
    ])('%s', async (_, flags, expected) => {
        setFlags(flags)
        await navigate({ push: urls.transactional() })

        expect(arrivals()).toEqual(expected)
    })

    it('records an arrival on persisted flags before fresh flags arrive', async () => {
        cleanup()
        await boot([FEATURE_FLAGS.EMAIL_MESSAGING_HOME])
        await navigate({ push: urls.broadcasts() })
        const arrival = { surface: 'broadcasts', via: 'legacy', flag_enabled: true }
        expect(arrivals()).toEqual([arrival])

        setFlags([FEATURE_FLAGS.EMAIL_MESSAGING_HOME])

        expect(arrivals()).toEqual([arrival])
    })

    it.each([urls.workflows('calendar'), urls.broadcasts('calendar')])(
        'keeps the surface when flags change while the next scene loads, from %s',
        async (calendarUrl) => {
            setFlags([])
            await navigate({ push: calendarUrl })
            let finishLoading = (): void => {}
            insightsLoads = new Promise((resolve) => {
                finishLoading = resolve
            })
            jest.useFakeTimers()

            act(() => router.actions.push(urls.savedInsights()))
            setFlags([FEATURE_FLAGS.EMAIL_MESSAGING_HOME])
            act(() => router.actions.push(calendarUrl))
            jest.useRealTimers()

            await act(async () => {
                finishLoading()
                await expectLogic(sceneLogic).toFinishAllListeners()
            })
            expect(arrivedSurfaces()).toEqual(['calendar'])
        }
    )

    it('records transactional once its flag arrives after the scene opened', async () => {
        setFlags([])
        await navigate({ push: urls.transactional() })

        setFlags([FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API])

        expect(screen.getByText('Transactional')).toBeInTheDocument()
        expect(arrivals()).toEqual([{ surface: 'transactional', via: 'legacy', flag_enabled: false }])
    })

    it('records no transactional arrival when its flag arrives as the person leaves', async () => {
        setFlags([])
        await navigate({ push: urls.transactional() })

        await act(async () => {
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API], {
                [FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API]: true,
            })
            router.actions.push(urls.dashboards())
            await expectLogic(sceneLogic).toFinishAllListeners()
        })

        expect(screen.getByText('Dashboards')).toBeInTheDocument()
        expect(arrivals()).toEqual([])
    })

    it('records a transactional arrival when its flag arrives while leaving and the person comes back', async () => {
        setFlags([])
        await navigate({ push: urls.transactional() })
        insightsLoads = new Promise(() => {})
        jest.useFakeTimers()

        act(() => router.actions.push(urls.savedInsights()))
        setFlags([FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API])
        act(() => router.actions.push(urls.transactional()))
        jest.useRealTimers()

        expect(screen.getByText('Transactional')).toBeInTheDocument()
        expect(arrivedSurfaces()).toEqual(['transactional'])
    })

    it('records the list when the person comes back to Broadcasts while the next scene loads', async () => {
        setFlags([])
        await navigate({ push: urls.broadcasts('calendar') })
        transactionalLoads = new Promise(() => {})
        jest.useFakeTimers()

        act(() => router.actions.push(urls.transactional()))
        act(() => router.actions.push(urls.broadcasts()))
        jest.useRealTimers()

        expect(screen.getByText('Broadcasts broadcasts')).toBeInTheDocument()
        expect(arrivedSurfaces()).toEqual(['calendar', 'broadcasts'])
    })

    it('records no transactional arrival when its flag arrives while the next scene loads', async () => {
        setFlags([])
        await navigate({ push: urls.transactional() })
        let finishLoading = (): void => {}
        insightsLoads = new Promise((resolve) => {
            finishLoading = resolve
        })
        jest.useFakeTimers()

        act(() => router.actions.push(urls.savedInsights()))
        setFlags([FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API])
        expect(screen.getByText('Transactional')).toBeInTheDocument()
        jest.useRealTimers()

        await act(async () => {
            finishLoading()
            await expectLogic(sceneLogic).toFinishAllListeners()
        })
        expect(screen.getByText('Insights')).toBeInTheDocument()
        expect(arrivals()).toEqual([])
    })

    it('records only the tab that renders when a route change replaces another in one batch', async () => {
        setFlags([])
        await navigate({ push: urls.workflows('calendar') })

        await act(async () => {
            router.actions.push(urls.workflows('library'))
            router.actions.replace(urls.workflows('settings'))
            await expectLogic(sceneLogic).toFinishAllListeners()
        })

        expect(screen.getByText('Workflows settings')).toBeInTheDocument()
        expect(arrivedSurfaces()).toEqual(['calendar', 'setup'])
    })
})
