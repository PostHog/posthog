import '@testing-library/jest-dom'

import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic, Provider, useValues } from 'kea'

import { experimentLogic } from 'scenes/experiments/experimentLogic'
import { experimentMetricsLogic } from 'scenes/experiments/experimentMetricsLogic'
import { Metrics } from 'scenes/experiments/MetricsView/new/Metrics'
import { BREAKDOWN_NULL_DISPLAY, BREAKDOWN_NULL_STRING_LABEL } from 'scenes/insights/utils'

import experiment from '~/mocks/fixtures/api/experiments/experiment_with_mean_metric.json'
import exposures from '~/mocks/fixtures/api/experiments/exposure_query_result.json'
import mean from '~/mocks/fixtures/api/experiments/mean_metric_result.json'
import { useMocks } from '~/mocks/jest'
import type { Mocks } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { Experiment } from '~/types'

import { ExperimentRefreshButton } from 'products/experiments/frontend/components/ExperimentMetaBar/ExperimentRefreshButton'
import { recalculationMocks } from 'products/experiments/frontend/stories/recalculationMocks'

const metric = experiment.metrics[0]
const fixture = {
    ...experiment,
    metrics: [{ ...metric, breakdownFilter: { breakdowns: [{ type: 'event', property: 'plan_tier' }] } }],
}
const run = (value: string): Mocks =>
    recalculationMocks(fixture, () => ({
        ...mean,
        last_refresh: null,
        breakdown_results: [{ breakdown_value: [value], baseline: mean.baseline, variants: mean.variant_results }],
    }))

function RefreshResults(): JSX.Element {
    const { experiment } = useValues(experimentLogic)
    return <ExperimentRefreshButton experiment={experiment} />
}

describe('experiment breakdowns', () => {
    let logic: ReturnType<typeof experimentLogic.build>

    beforeEach(() => {
        jest.spyOn(HTMLTableCellElement.prototype, 'offsetWidth', 'get').mockReturnValue(100)
        useMocks({
            get: {
                ...run(BREAKDOWN_NULL_STRING_LABEL).get,
                '/api/projects/:team_id/experiment_holdouts/': { results: [] },
                '/api/projects/:team_id/experiment_saved_metrics/': { results: [], count: 0 },
                '/api/projects/:team_id/property_definitions/seen_together': {},
            },
            post: { '/api/environments/:team_id/query/:kind': exposures },
        })
        initKeaTests()
        logic = experimentLogic({ experimentId: fixture.id })
        logic.mount()
        logic.actions.setUnmodifiedExperiment(fixture as unknown as Experiment)
        logic.actions.setExperiment(fixture as unknown as Experiment)
    })

    afterEach(() => {
        cleanup()
        logic.unmount()
        jest.restoreAllMocks()
    })

    it.each([
        { outcome: 'a named group', value: 'Pro', label: 'Pro', hints: 0 },
        { outcome: 'only None', value: BREAKDOWN_NULL_STRING_LABEL, label: BREAKDOWN_NULL_DISPLAY, hints: 1 },
        { outcome: 'a failed save', value: null, label: BREAKDOWN_NULL_DISPLAY, hints: 0 },
    ])('waits for the new breakdown after a property change with $outcome', async ({ value, label, hints }) => {
        let save!: () => void
        const pending = new Promise<void>((resolve) => {
            save = resolve
        })
        useMocks({
            patch: {
                '/api/projects/:team_id/experiments/:id/': async ({ request }) => {
                    const update = (await request.json()) as Partial<typeof fixture>
                    await pending
                    return value === null
                        ? [400, { detail: 'Could not save the experiment.' }]
                        : { ...fixture, ...update }
                },
            },
        })
        const user = userEvent.setup()
        render(
            <Provider>
                <BindLogic logic={experimentLogic} props={{ experimentId: fixture.id }}>
                    <RefreshResults />
                    <Metrics />
                </BindLogic>
            </Provider>
        )
        const toggle = (await screen.findByText('Only “None” shown')).closest('button')!
        await user.click(within(toggle).getByRole('button'))
        expect(screen.queryByText('plan_tier')).not.toBeInTheDocument()
        act(() => logic.actions.updateMetricBreakdown(metric.uuid, { type: 'event', property: 'platform' }))
        expect(logic.values.experimentUpdateLoading).toBe(true)
        const platform = screen.getByText('platform')
        expect(screen.getByText('1.65')).toBeVisible()
        expect(screen.queryByText('Only “None” shown')).not.toBeInTheDocument()
        await user.click(platform.closest('button')!)
        expect(screen.getByText(BREAKDOWN_NULL_DISPLAY)).toBeVisible()
        expect(screen.queryByRole('note')).not.toBeInTheDocument()

        await user.keyboard('{Enter}')
        if (value !== null) {
            useMocks(run(value))
        }
        save()
        await waitFor(() => expect(logic.values.experimentUpdateLoading).toBe(false))
        await waitFor(() => expect(screen.queryAllByText('Only “None” shown')).toHaveLength(hints))
        await user.click((await screen.findByText('platform')).closest('button')!)
        expect(await screen.findByText(label)).toBeVisible()
        expect(screen.queryAllByRole('note')).toHaveLength(hints)

        const metrics = experimentMetricsLogic({ experiment: logic.values.experiment })
        const previous = metrics.values.primaryMetricsResults[0]
        useMocks(run(value ?? BREAKDOWN_NULL_STRING_LABEL))
        await user.click(screen.getByLabelText('Refresh results'))
        await waitFor(() => expect(metrics.values.primaryMetricsResults[0]).not.toBe(previous))
        await waitFor(() => expect(metrics.values.isRecalculating).toBe(false))
        expect(logic.values.unmodifiedExperiment?.metrics[0]).toMatchObject({
            uuid: metric.uuid,
            breakdownFilter: { breakdowns: [{ property: value === null ? 'plan_tier' : 'platform' }] },
        })
        expect(screen.queryAllByText('Only “None” shown')).toHaveLength(hints)
        await user.click(screen.getByText('platform').closest('button')!)
        expect(screen.getByText(label)).toBeVisible()
        expect(screen.queryAllByRole('note')).toHaveLength(hints)
    })
})
