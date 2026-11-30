import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { messagingSurfaceArrivalLogic } from './messagingSurfaceArrivalLogic'

jest.mock('posthog-js')

const blankScene = (): any => ({ scene: { component: () => null, logic: null } })
const scenes: any = {
    [Scene.Broadcasts]: blankScene,
    [Scene.Transactional]: blankScene,
    [Scene.Workflows]: blankScene,
    [Scene.Dashboards]: blankScene,
}

type Step = { push: string } | { replace: string; search: Record<string, string> }

async function visit(step: Step): Promise<void> {
    await expectLogic(sceneLogic, () => {
        if ('push' in step) {
            router.actions.push(step.push)
        } else {
            router.actions.replace(step.replace, step.search)
        }
    }).toDispatchActions(['setScene'])
}

function arrivals(): Record<string, unknown>[] {
    return jest
        .mocked(posthog.capture)
        .mock.calls.filter(([event]) => event === 'messaging surface viewed')
        .map(([, properties]) => properties as Record<string, unknown>)
}

describe('messagingSurfaceArrivalLogic', () => {
    const setFlags = (flags: string[]): void => {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
    }

    beforeEach(async () => {
        jest.mocked(posthog.capture).mockClear()
        initKeaTests()
        setFlags([FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API])
        sceneLogic({ scenes }).mount()
        await visit({ push: urls.dashboards() })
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
            'leaving for a non-messaging scene resets it',
            [{ push: urls.broadcasts() }, { push: urls.dashboards() }, { push: urls.broadcasts() }],
            ['broadcasts', 'broadcasts'],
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
        messagingSurfaceArrivalLogic.mount()
        for (const step of steps) {
            await visit(step)
        }

        expect(arrivals().map(({ surface }) => surface)).toEqual(surfaces)
    })

    it('reports the surface the scene opened on when the scene mounts the logic', async () => {
        await visit({ push: urls.broadcasts('calendar') })
        const unmount = messagingSurfaceArrivalLogic.mount()
        unmount()
        await visit({ push: urls.transactional() })
        messagingSurfaceArrivalLogic.mount()

        expect(arrivals()).toEqual([
            { surface: 'calendar', via: 'legacy', flag_enabled: false },
            { surface: 'transactional', via: 'legacy', flag_enabled: false },
        ])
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
        messagingSurfaceArrivalLogic.mount()
        await visit({ push: urls.transactional() })

        expect(arrivals()).toEqual(expected)
    })
})
