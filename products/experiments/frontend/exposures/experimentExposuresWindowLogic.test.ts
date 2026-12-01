import { expectLogic } from 'kea-test-utils'

import { projectLogic } from 'scenes/projectLogic'

import experimentJson from '~/mocks/fixtures/api/experiments/_experiment_launched.json'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { Experiment } from '~/types'

import { experimentLogic } from 'products/experiments/frontend/experimentLogic'
import { type RecalculationPayload, experimentMetricsLogic } from 'products/experiments/frontend/experimentMetricsLogic'

import { experimentExposuresWindowLogic } from './experimentExposuresWindowLogic'

const EXPERIMENT = experimentJson as unknown as Experiment
const FIRST_WINDOW = '2024-03-01T12:00:00Z'
const NEXT_WINDOW = '2024-03-02T12:00:00Z'

const run = (
    status: RecalculationPayload['status'],
    queryTo: string,
    id = `run-${status}-${queryTo}`
): RecalculationPayload =>
    ({
        id,
        status,
        total_metrics: 0,
        completed_metrics: 0,
        failed_metrics: 0,
        completed_at: status === 'completed' ? queryTo : null,
        query_to: queryTo,
        results: [],
    }) as unknown as RecalculationPayload

describe('experimentExposuresWindowLogic', () => {
    let logic: ReturnType<typeof experimentExposuresWindowLogic.build>
    let metricsLogic: ReturnType<typeof experimentMetricsLogic.build>
    let mainLogic: ReturnType<typeof experimentLogic.build>

    beforeEach(async () => {
        useMocks({
            get: {
                '/api/projects/:team/experiments/:id': EXPERIMENT,
                '/api/projects/:team_id/experiments/:id/metrics_recalculation/latest/': () => [
                    200,
                    run('completed', FIRST_WINDOW),
                ],
            },
            post: {
                '/api/environments/:team/query/:kind': () => [200, {}],
            },
        })
        initKeaTests()
        await expectLogic(projectLogic).toMatchValues({ currentProjectId: expect.any(Number) })

        mainLogic = experimentLogic({ experimentId: EXPERIMENT.id })
        mainLogic.mount()
        mainLogic.actions.setExperiment(EXPERIMENT)
        metricsLogic = experimentMetricsLogic({ experiment: EXPERIMENT })
        metricsLogic.mount()
        await expectLogic(metricsLogic).toDispatchActions(['setCurrentRecalculation'])

        logic = experimentExposuresWindowLogic({ experiment: EXPERIMENT })
        logic.mount()
        await expectLogic(mainLogic).toDispatchActions(['loadExposures', 'loadExposuresSuccess'])
        expect(mainLogic.values.exposuresAsOf).toEqual(FIRST_WINDOW)
    })

    afterEach(() => {
        logic.unmount()
        metricsLogic.unmount()
        mainLogic.unmount()
    })

    it.each([
        ['a finished run moves the window', run('completed', NEXT_WINDOW), true, true],
        ['a partly failed run moves the window', run('failed', NEXT_WINDOW), true, true],
        ['a later run on the same window, such as a retry', run('completed', FIRST_WINDOW, 'retry'), true, false],
        ['a run in flight', run('in_progress', NEXT_WINDOW), false, false],
        ['the same run again', run('completed', FIRST_WINDOW), false, false],
    ])('%s', async (_, recalculation, reloadsHealth, movesWindow) => {
        const assertion = expectLogic(mainLogic, () => {
            metricsLogic.actions.setCurrentRecalculation(recalculation)
        })
        if (reloadsHealth) {
            await assertion.toDispatchActions([
                ({ type, payload }) =>
                    type === mainLogic.actionTypes.loadExperimentHealth && (payload as unknown) === 'results_run',
            ])
        } else {
            await assertion.toNotHaveDispatchedActions(['loadExperimentHealth'])
        }
        await expectLogic(mainLogic).toFinishAllListeners()
        expect(mainLogic.values.exposuresAsOf).toEqual(movesWindow ? NEXT_WINDOW : FIRST_WINDOW)
    })

    it("doesn't reload the health for the page's first read of the latest run", async () => {
        logic.unmount()
        metricsLogic.unmount()

        await expectLogic(mainLogic, () => {
            logic.mount()
        })
            .toDispatchActions([experimentMetricsLogic({ experiment: EXPERIMENT }).actionTypes.setCurrentRecalculation])
            .toFinishAllListeners()
            .toNotHaveDispatchedActions(['loadExperimentHealth'])
        metricsLogic.mount()
    })

    it.each([
        ['succeeds', 200],
        ['fails', 500],
    ])('keeps the newer window when an older load %s last', async (_, olderStatus) => {
        let releaseOlder: () => void = () => {}
        const olderHeld = new Promise<void>((resolve) => {
            releaseOlder = resolve
        })
        useMocks({
            post: {
                '/api/environments/:team/query/:kind': async ({ request }) => {
                    const { query } = (await request.json()) as { query: { as_of: string | null } }
                    if (query.as_of === FIRST_WINDOW) {
                        await olderHeld
                        return [olderStatus, { as_of: query.as_of }]
                    }
                    return [200, { as_of: query.as_of }]
                },
            },
        })

        mainLogic.actions.loadExposures()
        await expectLogic(mainLogic, () => {
            metricsLogic.actions.setCurrentRecalculation(run('completed', NEXT_WINDOW))
        }).toDispatchActions(['loadExposuresSuccess'])
        releaseOlder()

        await expectLogic(mainLogic).toFinishAllListeners()
        expect(mainLogic.values.exposures).toEqual({ as_of: NEXT_WINDOW })
        expect(mainLogic.values.exposuresAsOf).toEqual(NEXT_WINDOW)
    })

    it('sends a failed reload again on the next mount', async () => {
        useMocks({ post: { '/api/environments/:team/query/:kind': () => [500, { detail: 'Unavailable' }] } })
        await expectLogic(mainLogic, () => {
            metricsLogic.actions.setCurrentRecalculation(run('completed', NEXT_WINDOW))
        }).toDispatchActions(['loadExposures', 'loadExposuresFailure'])
        expect(mainLogic.values.exposuresAsOf).toBeNull()

        logic.unmount()
        logic.mount()

        await expectLogic(mainLogic).toDispatchActions(['loadExposures'])
        expect(mainLogic.values.exposuresAsOf).toEqual(NEXT_WINDOW)
    })
})
