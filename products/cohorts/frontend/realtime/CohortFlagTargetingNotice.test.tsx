import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { toPaginatedResponse } from '~/mocks/handlers'
import { useMocks } from '~/mocks/jest'
import { cohortsModel } from '~/models/cohortsModel'
import { initKeaTests } from '~/test/init'
import { AnyPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import type { CohortRealtimeReadinessApi } from '../generated/api.schemas'
import { CohortFlagTargetingNotice } from './CohortFlagTargetingNotice'

const readiness = (
    state: CohortRealtimeReadinessApi['state'],
    overrides: Partial<CohortRealtimeReadinessApi> = {}
): CohortRealtimeReadinessApi => ({
    state,
    ready_at: null,
    build: null,
    reason: null,
    history_limit_days: null,
    ...overrides,
})

const cohortCondition = (value: number | string): AnyPropertyFilter =>
    ({ type: PropertyFilterType.Cohort, key: 'id', value, operator: PropertyOperator.In }) as AnyPropertyFilter

let served: CohortRealtimeReadinessApi | null
let listed: boolean

const cohort = (): Record<string, unknown> => ({
    id: 1,
    name: 'Viewed pricing this week',
    is_static: served?.state === 'static',
    filters: { properties: { type: 'AND', values: [] } },
    realtime: served,
})

async function renderNotice(
    realtime: CohortRealtimeReadinessApi | null,
    properties: AnyPropertyFilter[] = [cohortCondition(1)]
): Promise<HTMLElement> {
    served = realtime
    cohortsModel.mount()
    await expectLogic(cohortsModel).toFinishAllListeners()
    return render(
        <Provider>
            <CohortFlagTargetingNotice properties={properties} />
        </Provider>
    ).container
}

const setPageHidden = (hidden: boolean): void => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
    act(() => {
        document.dispatchEvent(new Event('visibilitychange'))
    })
}

describe('CohortFlagTargetingNotice', () => {
    beforeEach(() => {
        listed = true
        useMocks({
            get: {
                '/api/projects/:team_id/cohorts/': () => [200, toPaginatedResponse(listed ? [cohort()] : [])],
                '/api/projects/:team_id/cohorts/:id/': () => [200, cohort()],
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
        delete (document as any).hidden
    })

    it.each([
        { name: 'off', realtime: readiness('off'), turnOn: true, planLimits: false },
        {
            name: 'off over the history limit',
            realtime: readiness('off', { reason: 'history_over_limit', history_limit_days: 30 }),
            turnOn: false,
            planLimits: true,
        },
        {
            name: 'off for a time range realtime cohorts can not follow',
            realtime: readiness('off', { reason: 'unsupported_time_range' }),
            turnOn: false,
            planLimits: false,
        },
        {
            name: 'off for a reason this bundle predates',
            realtime: readiness('off', { reason: 'added_after_this_bundle' as CohortRealtimeReadinessApi['reason'] }),
            turnOn: false,
            planLimits: false,
        },
        { name: 'building', realtime: readiness('building'), turnOn: false, planLimits: false },
        { name: 'rebuilding', realtime: readiness('rebuilding'), turnOn: false, planLimits: false },
        { name: 'needs_attention', realtime: readiness('needs_attention'), turnOn: false, planLimits: false },
        { name: 'daily', realtime: readiness('daily'), turnOn: false, planLimits: false },
    ])('offers only what a person can do for a cohort that is $name', async ({ realtime, turnOn, planLimits }) => {
        await renderNotice(realtime)

        await waitFor(() => {
            expect(screen.getByText('Viewed pricing this week')).toBeInTheDocument()
        })
        expect(!!screen.queryByText('Turn on real-time')).toBe(turnOn)
        expect(!!screen.queryByText('See plan limits')).toBe(planLimits)
    })

    it.each([
        {
            name: 'a reason this bundle words',
            reason: 'action_criteria',
            shows: /real-time cohorts can't match on/,
            generic: false,
        },
        {
            name: 'a reason this bundle predates',
            reason: 'added_after_this_bundle',
            shows: /once-a-day calculation/,
            generic: true,
        },
    ])('explains a cohort kept off realtime by $name', async ({ reason, shows, generic }) => {
        await renderNotice(readiness('daily', { reason: reason as CohortRealtimeReadinessApi['reason'] }))

        await waitFor(() => {
            expect(screen.getByText('Viewed pricing this week')).toBeInTheDocument()
        })
        expect(screen.getByText(shows)).toBeInTheDocument()
        expect(!!screen.queryByText(/once-a-day calculation/)).toBe(generic)
    })

    it.each([
        { state: 'off', reason: 'unsupported_time_range', shows: /whole days back from today/ },
        { state: 'off', reason: 'added_after_this_bundle', shows: /Real-time can't be turned on for it/ },
        { state: 'needs_attention', reason: 'unsupported_time_range', shows: /whole days back from today/ },
    ] as const)('explains a cohort that is $state with the reason $reason', async ({ state, reason, shows }) => {
        await renderNotice(readiness(state, { reason: reason as CohortRealtimeReadinessApi['reason'] }))

        expect(await screen.findByText(shows)).toBeInTheDocument()
    })

    it.each([
        { name: 'ready', realtime: readiness('ready') },
        { name: 'matched on person properties', realtime: readiness('person_properties') },
        { name: 'static', realtime: readiness('static') },
        { name: 'outside the realtime rollout', realtime: null },
    ])('says nothing about a cohort that is $name', async ({ realtime }) => {
        const container = await renderNotice(realtime)

        expect(container).toBeEmptyDOMElement()
    })

    it.each([
        {
            name: 'with notifications on',
            notifications: true,
            startsOff: true,
            promises: "We'll notify you when it's ready.",
        },
        {
            name: 'with notifications on, on an instance that sends email',
            notifications: true,
            emailServiceAvailable: true,
            startsOff: true,
            promises: "We'll notify you in PostHog and by email when it's ready.",
        },
        { name: 'with notifications off', notifications: false, startsOff: true, promises: null },
        { name: 'already preparing before this editor', notifications: true, startsOff: false, promises: null },
    ])(
        'shows the cohort preparing after a turn-on from the row, $name',
        async ({ notifications, emailServiceAvailable = false, startsOff, promises }) => {
            useMocks({
                post: {
                    '/api/projects/:team_id/cohorts/:id/realtime/': () => {
                        served = readiness('building')
                        return [200, cohort()]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.REAL_TIME_NOTIFICATIONS]: notifications })
            await renderNotice(readiness(startsOff ? 'off' : 'building'))
            preflightLogic.actions.loadPreflightSuccess({
                ...preflightLogic.values.preflight,
                email_service_available: emailServiceAvailable,
            } as any)

            if (startsOff) {
                fireEvent.click(await screen.findByText('Turn on real-time'))
            }

            const preparing = await screen.findByText(/PostHog is preparing/)
            expect(preparing.textContent?.match(/(?<=under 30 minutes\. ).+$/)?.[0] ?? null).toBe(promises)
        }
    )

    it('reads a cohort created after the shared model listed cohorts', async () => {
        listed = false

        await renderNotice(readiness('off'))

        expect(await screen.findByText('Turn on real-time')).toBeInTheDocument()
    })

    it('reads a cohort the shared model missed again when the tab comes back after its read failed', async () => {
        listed = false
        let readFails = true
        useMocks({
            get: {
                '/api/projects/:team_id/cohorts/:id/': () => (readFails ? [500, {}] : [200, cohort()]),
            },
        })
        await renderNotice(readiness('off'))
        await expectLogic(cohortsModel).toDispatchActions(['loadCohortsByIdsFailure'])
        readFails = false

        setPageHidden(true)
        setPageHidden(false)

        expect(await screen.findByText('Turn on real-time')).toBeInTheDocument()
    })

    it('lists a cohort once when the set names it twice', async () => {
        await renderNotice(readiness('off'), [cohortCondition(1), cohortCondition('1')])

        await waitFor(() => {
            expect(screen.getAllByText('Turn on real-time')).toHaveLength(1)
        })
    })
})
