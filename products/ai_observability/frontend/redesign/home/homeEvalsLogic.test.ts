import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { EvaluationsOverviewApi } from '../../generated/api.schemas'
import { shellScopeLogic } from '../shell/shellScopeLogic'
import { homeEvalsLogic } from './homeEvalsLogic'
import { EVALS_OVERVIEW, makeEvalResult, makeEvalsOverview } from './homeFixtures'

const OVERVIEW_URL = '/api/projects/:team_id/evaluations/overview/'

type Answer = [number, unknown]

describe('homeEvalsLogic', () => {
    let requests: Record<string, string>[]
    let answer: () => Answer | Promise<Answer>
    let logic: ReturnType<typeof homeEvalsLogic.build>

    async function mount(): Promise<void> {
        logic = homeEvalsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    }

    async function setRange(dateFrom: string, dateTo: string | null = null): Promise<void> {
        shellScopeLogic.actions.setDateRange(dateFrom, dateTo)
        await expectLogic(logic).toFinishAllListeners()
    }

    beforeEach(() => {
        localStorage.clear()
        requests = []
        answer = () => [200, EVALS_OVERVIEW]
        useMocks({
            get: {
                [OVERVIEW_URL]: ({ request }) => {
                    requests.push(Object.fromEntries(new URL(request.url).searchParams))
                    return answer()
                },
            },
        })
        initKeaTests()
        router.actions.push(urls.aiObservabilityDashboard())
    })

    afterEach(() => {
        logic.unmount()
        resumeKeaLoadersErrors()
    })

    it('sends the shell range as it is and reads the overview', async () => {
        await mount()

        expect(requests).toEqual([{ date_from: '-24h' }])
        expect(logic.values).toMatchObject({ overview: EVALS_OVERVIEW, failure: null })

        await setRange('-7d', '-1d')

        expect(requests.at(-1)).toEqual({ date_from: '-7d', date_to: '-1d' })
    })

    it('a period too long for the overview is range_too_long, not a failed read, and the links drop the range', async () => {
        answer = () => [
            400,
            { type: 'validation_error', code: 'period_too_long', detail: 'Too long', attr: 'date_from' },
        ]
        logic = homeEvalsLogic()

        await expectLogic(logic, () => {
            logic.mount()
        })
            .toDispatchActions(['rangeRefused', 'loadEvalsToInspectSuccess'])
            .toNotHaveDispatchedActions(['loadEvalsToInspectFailure'])
        expect(logic.values).toMatchObject({ failure: null, overview: null, sectionState: 'range_too_long' })
        expect(logic.values.viewAllHref).toBe('/ai-evals/evaluations')

        answer = () => [200, EVALS_OVERVIEW]
        await setRange('-7d')

        expect(logic.values.sectionState).toBe('ok')
    })

    it('toInspect is the five lowest urgencyRank', async () => {
        await mount()

        expect(logic.values.toInspect.map((row) => row.id)).toEqual([
            'eval-sql',
            'eval-tone',
            'eval-sentiment',
            'eval-grounded',
            'eval-helpful',
        ])
    })

    it.each([
        { status: 403, failure: 'forbidden' },
        { status: 500, failure: 'error' },
        { status: 400, failure: 'error' },
    ])('a $status sets failure $failure', async ({ status, failure }) => {
        silenceKeaLoadersErrors()
        answer = () => [status, { detail: 'nope' }]
        await mount()

        expect(logic.values).toMatchObject({
            failure,
            overview: null,
            sectionState: failure === 'error' ? 'failed' : failure,
        })
    })

    it.each([
        { name: 'no evaluations is no_evals', overview: makeEvalsOverview([]), state: 'no_evals' },
        {
            name: 'nothing graded in the range is no_results, even with results in the previous period',
            overview: makeEvalsOverview([makeEvalResult({ gradedCount: 0, previousGradedCount: 12 })]),
            state: 'no_results',
        },
        { name: 'graded results in the range is ok', overview: EVALS_OVERVIEW, state: 'ok' },
    ])('$name', async ({ overview, state }) => {
        answer = () => [200, overview]
        await mount()

        expect(logic.values.sectionState).toBe(state)
    })

    it('evals that errored or went silent show even when nothing in the range was graded', async () => {
        answer = () => [
            200,
            makeEvalsOverview([
                makeEvalResult({ id: 'eval-silent', gradedCount: 0, attentionReasons: ['silent'], urgencyRank: 1 }),
                makeEvalResult({ id: 'eval-errored', gradedCount: 0, attentionReasons: ['errored'], urgencyRank: 0 }),
            ]),
        ]
        await mount()

        expect(logic.values.sectionState).toBe('ok')
        expect(logic.values.toInspect.map((row) => row.id)).toEqual(['eval-errored', 'eval-silent'])
    })

    it('a superseded read does not land', async () => {
        let release = (): void => {}
        const held = new Promise<void>((resolve) => (release = resolve))
        const latest: EvaluationsOverviewApi = makeEvalsOverview([makeEvalResult({ id: 'latest' })])
        answer = async () => {
            await held
            return [200, EVALS_OVERVIEW]
        }
        logic = homeEvalsLogic()
        logic.mount()
        await waitFor(() => expect(requests).toHaveLength(1))

        answer = () => [200, latest]
        shellScopeLogic.actions.setDateRange('-7d', null)
        await waitFor(() => expect(logic.values.overview).toEqual(latest))
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.overview).toEqual(latest)
    })

    it('viewAllHref and rowHref carry the whole days the overview covered', async () => {
        await mount()

        expect(logic.values.viewAllHref).toBe('/ai-evals/evaluations?date_from=2026-11-12&date_to=2026-11-18')
        expect(logic.values.rowHref('eval-tone')).toBe(
            '/ai-evals/evaluations/eval-tone?date_from=2026-11-12&date_to=2026-11-18'
        )
    })
})
