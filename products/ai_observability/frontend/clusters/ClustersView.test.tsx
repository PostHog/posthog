import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { findChart, getChartTooltip, setupChartTests } from '@posthog/quill-charts/testing'

import api from 'lib/api'
import { ProductEmptyStateGate } from 'lib/components/ProductEmptyState/ProductEmptyStateGate'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, PropertyFilterType, PropertyOperator } from '~/types'

import { clustersEmptyState } from '../emptyState/clustersEmptyState'
import { traceDrawerLogic } from '../redesign/trace/traceDrawerLogic'
import { clusteringConfigLogic } from './clusteringConfigLogic'
import { ClustersView } from './ClustersView'

describe('ClustersView', () => {
    const originalPointerEvent = window.PointerEvent
    beforeAll(() => {
        window.PointerEvent ??= MouseEvent as typeof PointerEvent
    })
    afterAll(() => {
        window.PointerEvent = originalPointerEvent
    })

    it.each([false, true])('turns Patterns off and back on (Quill: %s)', async (railEnabled) => {
        const config = { enabled: true, event_filters: [], created_at: '', updated_at: '' }
        useMocks({
            get: {
                '/api/projects/:teamId/llm_analytics/clustering_config/': () => config,
            },
            post: {
                '/api/projects/:teamId/llm_analytics/clustering_config/set_enabled/': async ({ request }) => {
                    config.enabled = ((await request.json()) as { enabled: boolean }).enabled
                    return config
                },
            },
        })
        initKeaTests()
        window.POSTHOG_APP_CONTEXT!.resource_access_control = {
            ...window.POSTHOG_APP_CONTEXT!.resource_access_control,
            [AccessControlResourceType.AiObservabilityClusters]: AccessControlLevel.Editor,
        }
        const query = jest.spyOn(api, 'queryHogQL').mockResolvedValue({ results: [] })
        teamLogic.mount()
        await expectLogic(teamLogic).toFinishAllListeners()
        const logic = clusteringConfigLogic()
        logic.mount()
        try {
            await expectLogic(logic).toFinishAllListeners()
            render(<ClustersView />)
            act(() =>
                featureFlagLogic.actions.setFeatureFlags(railEnabled ? [FEATURE_FLAGS.TODAY_RAIL_NAV] : [], {
                    [FEATURE_FLAGS.TODAY_RAIL_NAV]: railEnabled,
                })
            )
            expect(screen.getByLabelText('Pattern configurations')).toBeVisible()
            expect(screen.queryByText('Evaluations')).not.toBeInTheDocument()
            const toggle = await screen.findByLabelText('Patterns enabled', { selector: '[role="switch"]' })
            expect(toggle).toBeEnabled()
            await userEvent.click(toggle)
            await waitFor(() => expect(config.enabled).toBe(false))
            expect(
                await screen.findByText('Patterns is off. Enable it to include this project in scheduled runs.')
            ).toBeVisible()
            const disabledToggle = screen.getByLabelText('Patterns disabled', { selector: '[role="switch"]' })
            expect(disabledToggle).not.toBeChecked()
            expect(
                screen.getByText('No pattern runs yet. Enable Patterns to start finding patterns in your data.')
            ).toBeVisible()
            expect(screen.queryByText(/after the first automatic run/)).not.toBeInTheDocument()
            await userEvent.click(disabledToggle)
            await waitFor(() => expect(config.enabled).toBe(true))
            expect(await screen.findByLabelText('Patterns enabled', { selector: '[role="switch"]' })).toBeChecked()
        } finally {
            act(() => featureFlagLogic.actions.setFeatureFlags([], {}))
            cleanup()
            logic.unmount()
            query.mockRestore()
        }
    })
})

describe('cluster setup and jobs', () => {
    setupChartTests()

    const jobId = '019cb7f3-a126-7809-bffc-7f13bffe1325'
    let query: jest.SpyInstance
    let config: { enabled: boolean; event_filters: []; created_at: string; updated_at: string }
    const allTraces = { id: jobId, name: 'All traces', analysis_level: 'trace', event_filters: [], enabled: true }
    let jobs: (typeof allTraces)[]
    let createdConfiguration: Record<string, unknown> | undefined

    beforeEach(async () => {
        jobs = [allTraces]
        createdConfiguration = undefined
        config = { enabled: false, event_filters: [], created_at: '', updated_at: '' }
        useMocks({
            get: {
                '/api/projects/:teamId/llm_analytics/clustering_config/': () => config,
                '/api/projects/:teamId/llm_analytics/clustering_jobs/': () => ({ results: jobs }),
            },
            post: {
                '/api/projects/:teamId/llm_analytics/clustering_jobs/': async ({ request }) => {
                    createdConfiguration = (await request.json()) as Record<string, unknown>
                    return { ...createdConfiguration, id: '019cb7f3-a126-7809-bffc-7f13bffe1326' }
                },
                '/api/projects/:teamId/llm_analytics/clustering_config/set_enabled/': async ({ request }) => {
                    config.enabled = ((await request.json()) as { enabled: boolean }).enabled
                    return config
                },
            },
        })
        initKeaTests()
        window.POSTHOG_APP_CONTEXT!.resource_access_control = {
            ...window.POSTHOG_APP_CONTEXT!.resource_access_control,
            [AccessControlResourceType.AiObservabilityClusters]: AccessControlLevel.Editor,
        }
        query = jest.spyOn(api, 'queryHogQL').mockResolvedValue({ results: [] })
        teamLogic.mount()
        await expectLogic(teamLogic).toFinishAllListeners()
        clusteringConfigLogic.mount()
        await expectLogic(clusteringConfigLogic).toFinishAllListeners()
    })

    afterEach(() => {
        cleanup()
        clusteringConfigLogic.unmount()
        query.mockRestore()
    })

    it.each([jobId, 'deleted-job', null])('shows just the run timestamp in the menu for job %s', async (jobId) => {
        query.mockImplementation(async (sql) => ({
            results: String(sql).includes('ORDER BY timestamp DESC')
                ? [['1_trace_20260107_120000', '2026-01-06', '2026-01-07T12:00:00Z', jobId]]
                : [],
        }))
        render(<ClustersView />)
        fireEvent.click(await screen.findByLabelText('Run date, Jan 6, 2026'))
        expect(await screen.findByText(/^Jan 7, 2026 \d+:\d{2} [AP]M$/)).toBeVisible()
    })

    it.each([false, true])(
        'scopes dates to the active configuration on entry and after switching pills (Quill: %s)',
        async (railEnabled) => {
            const generationId = '019cb7f3-a126-7809-bffc-7f13bffe1326'
            jobs.push({ ...allTraces, id: generationId, name: 'Issues', analysis_level: 'generation' })
            const stamp = '2026-01-07T12:00:00Z'
            query.mockImplementation(async (sql) => ({
                results: String(sql).includes('ORDER BY timestamp DESC')
                    ? [
                          [`1_trace_20260107_120000_${jobId}`, stamp, stamp, jobId],
                          [`1_generation_20260107_120000_${generationId}`, stamp, stamp, generationId],
                          ['1_trace_20260105_110000', '2026-01-05', '2026-01-05T11:00:00Z', 'another-job'],
                          ['1_generation_20260104_100000', '2026-01-04', '2026-01-04T10:00:00Z'],
                          [`1_generation_20260106_120000_${generationId}`, '2026-01-06', '2026-01-06T12:00:00Z'],
                      ]
                    : [],
            }))
            render(<ClustersView />)
            act(() =>
                featureFlagLogic.actions.setFeatureFlags(railEnabled ? [FEATURE_FLAGS.TODAY_RAIL_NAV] : [], {
                    [FEATURE_FLAGS.TODAY_RAIL_NAV]: railEnabled,
                })
            )
            expect(await screen.findByLabelText('Edit All traces')).toBeVisible()
            await userEvent.click(await screen.findByLabelText(/Run date, Jan 7/))
            const optionRole = railEnabled ? 'option' : 'menuitem'
            expect(await screen.findAllByRole(optionRole)).toHaveLength(1)
            await userEvent.click(screen.getByText(/^Jan 7, 2026 \d+:\d{2} [AP]M$/))
            await userEvent.click(screen.getByLabelText('Issues'))
            expect(await screen.findByLabelText('Issues')).toHaveAttribute('aria-pressed', 'true')
            await userEvent.click(await screen.findByLabelText('Run date, Jan 7, 2026'))
            expect(await screen.findAllByRole(optionRole)).toHaveLength(2)
            expect(screen.getByText(/^Jan 7, 2026 \d+:\d{2} [AP]M$/)).toBeVisible()
            const historyQueries = (): number =>
                query.mock.calls.filter(([sql]) => String(sql).includes('ORDER BY timestamp DESC')).length
            const beforeDateChange = historyQueries()
            await userEvent.click(screen.getByText(/^Jan 6, 2026 \d+:\d{2} [AP]M$/))
            expect(await screen.findByLabelText('Run date, Jan 6, 2026')).toBeVisible()
            expect(historyQueries()).toBe(beforeDateChange)
            expect(screen.queryByText('Filter generations')).not.toBeInTheDocument()
            expect(screen.queryByText('Filter out internal and test users')).not.toBeInTheDocument()
            expect(router.values.searchParams.configuration).toBe(generationId)
            expect(
                query.mock.calls.some(
                    ([sql]) =>
                        String(sql).includes('$ai_trace_clusters') && String(sql).includes('$ai_generation_clusters')
                )
            ).toBe(true)
            await userEvent.click(screen.getByLabelText('All runs'))
            await userEvent.click(await screen.findByLabelText(/Run date, Jan 7/))
            expect(await screen.findAllByRole(optionRole)).toHaveLength(5)
            expect(screen.getByText(/Archived configuration \(trace\)/)).toBeVisible()
            await userEvent.click(screen.getByText(/Unassigned \(generation\)/))
            expect(await screen.findByLabelText('Run date, Jan 4, 2026')).toBeVisible()
        }
    )

    it.each(['cluster list', 'waiting screen'])(
        'keeps existing jobs and job creation reachable from the %s',
        async (page) => {
            config.enabled = true
            await expectLogic(clusteringConfigLogic, () =>
                clusteringConfigLogic.actions.loadConfig()
            ).toFinishAllListeners()
            render(
                page === 'cluster list' ? (
                    <ClustersView />
                ) : (
                    <ProductEmptyStateGate emptyState={clustersEmptyState}>
                        <div>Previous clusters</div>
                    </ProductEmptyStateGate>
                )
            )
            if (page === 'waiting screen') {
                fireEvent.click(await screen.findByText('Manage configurations'))
            }
            expect(await screen.findByText('All traces')).toBeVisible()
            fireEvent.click(screen.getByLabelText('New configuration'))
            const choice = page === 'cluster list' ? 'Intent' : 'Start from scratch'
            fireEvent.click(await screen.findByText(choice))
            expect(await screen.findByText('Create configuration')).toBeVisible()
            const editor = within(screen.getByRole('dialog'))
            expect(editor.getByText('Traces')).toBeVisible()
            const focus = editor.getByLabelText('What should traces in the same pattern have in common?')
            expect(focus).toHaveAccessibleDescription('Leave blank to group traces by overall similarity.')
            expect(editor.getByLabelText('Name')).toHaveValue(page === 'cluster list' ? 'Intent' : '')
            expect((focus as HTMLTextAreaElement).value).toEqual(
                page === 'cluster list' ? expect.stringContaining('task the user') : ''
            )
            fireEvent.change(focus, { target: { value: 'Identify timeouts.' } })
            fireEvent.click(editor.getByText('Generations'))
            expect(editor.getByLabelText('What should generations in the same pattern have in common?')).toHaveValue(
                'Identify timeouts.'
            )
            expect(editor.queryByText('Evaluations')).not.toBeInTheDocument()
            fireEvent.change(editor.getByLabelText('Name'), { target: { value: 'Timeouts' } })
            fireEvent.click(editor.getByText('Create configuration'))
            await waitFor(() =>
                expect(createdConfiguration).toEqual({
                    name: 'Timeouts',
                    focus: 'Identify timeouts.',
                    analysis_level: 'generation',
                    event_filters: [],
                    enabled: true,
                })
            )
        }
    )

    it('selects a configuration without runs and opens its editor', async () => {
        const generationId = '019cb7f3-a126-7809-bffc-7f13bffe1326'
        jobs.push({ ...allTraces, id: generationId, name: 'Issues', analysis_level: 'generation' })
        render(<ClustersView />)
        const badge = await screen.findByLabelText('Issues')
        fireEvent.click(badge)
        expect(badge).toHaveAttribute('aria-pressed', 'true')
        expect(await screen.findByText('No runs yet for this configuration.')).toBeVisible()
        expect(query.mock.calls.some(([sql]) => String(sql).includes(generationId))).toBe(true)
        fireEvent.click(screen.getByLabelText('Edit Issues'))
        const editor = within(await screen.findByRole('dialog'))
        expect(editor.getByLabelText('Name')).toHaveValue('Issues')
        expect(editor.getByLabelText('What should generations in the same pattern have in common?')).toBeVisible()
    })

    it('shows the project limit and keeps disabled configurations available to edit', async () => {
        jobs = Array.from({ length: 10 }, (_, index) => ({
            ...allTraces,
            id: `019cb7f3-a126-7809-bffc-7f13bffe132${index}`,
            name: `Configuration ${index + 1}`,
            analysis_level: index % 2 ? 'generation' : 'trace',
            enabled: index !== 9,
        }))
        render(<ClustersView />)
        expect(await screen.findByText("You've reached the limit of 10 configurations for this project.")).toBeVisible()
        const add = screen.getByLabelText('New configuration')
        expect(add).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(screen.getByLabelText('Configuration 10'))
        expect(await screen.findByLabelText('Edit Configuration 10')).toBeVisible()
    })

    it.each<['table' | 'map', boolean]>([
        ['table', false],
        ['table', true],
        ['map', false],
        ['map', true],
    ])('navigates all pattern members from the %s (legacy filters in URL: %s)', async (source, legacyFilters) => {
        const clusters = [0, 1].map((clusterId) => ({
            cluster_id: clusterId,
            title: `Cluster ${clusterId}`,
            description: '',
            size: 2,
            centroid: [],
            centroid_x: clusterId,
            centroid_y: 0,
            traces: Object.fromEntries(
                [0, 1].map((rank) => {
                    const id = `trace-${clusterId}-${rank}`
                    return [
                        id,
                        {
                            trace_id: id,
                            rank,
                            distance_to_centroid: 0,
                            x: clusterId ? rank * 2 - 1 : rank / 4,
                            y: clusterId ? rank * 2 - 1 : rank / 4,
                            timestamp: '2026-01-07T12:00:00Z',
                        },
                    ]
                })
            ),
        }))
        const runId = '1_trace_20260107_120000'
        query.mockImplementation(async (sql) => ({
            results: String(sql).includes('as total_items')
                ? [
                      [
                          runId,
                          '2026-01-01',
                          '2026-01-07',
                          4,
                          JSON.stringify(clusters),
                          '2026-01-07T12:00:00Z',
                          '{}',
                          'trace',
                      ],
                  ]
                : String(sql).includes('as run_id')
                  ? [[runId, '2026-01-07', '2026-01-07T12:00:00Z']]
                  : String(sql).includes('SELECT DISTINCT')
                    ? [['trace-0-0'], ['trace-1-0'], ['trace-1-1']]
                    : String(sql).includes('as error_count')
                      ? [
                            ['trace-0-0', 0, 0.25, 0, 0, 0],
                            ['trace-0-1', 0, 10, 0, 0, 0],
                            ['trace-1-0', 0, 2, 0, 0, 0],
                            ['trace-1-1', 0, 4, 0, 0, 0],
                        ]
                      : [],
        }))
        router.actions.push(
            `/ai-observability/clusters/${runId}`,
            legacyFilters
                ? {
                      filters: [
                          {
                              type: PropertyFilterType.Event,
                              key: 'environment',
                              value: 'production',
                              operator: PropertyOperator.Exact,
                          },
                      ],
                      filter_test_accounts: true,
                  }
                : {}
        )
        render(<ClustersView />)
        await screen.findByText('Cluster 0')
        expect(within(screen.getByLabelText('Patterns table')).getByLabelText('Run summary')).toHaveTextContent(
            '4 traces analyzed'
        )
        expect(screen.queryByText('Filter traces')).not.toBeInTheDocument()
        const cards = within(screen.getByLabelText('Pattern summary'))
        expect(await cards.findByText('3 s')).toBeVisible()
        expect(cards.getByText('10 s')).toBeVisible()
        expect(cards.getByText('4')).toBeVisible()
        const table = within(screen.getByLabelText('Patterns table'))
        const header = table.getByText('Avg. cost').closest('tr')
        const firstPattern = table.getByText('Cluster 0').closest('tr')
        expect(header?.lastElementChild).toHaveTextContent('P95 latency')
        expect(firstPattern?.lastElementChild).toHaveTextContent('10 s')
        if (source === 'map') {
            const chart = await findChart({ seriesCount: 2 })
            await waitFor(() => {
                fireEvent.mouseMove(chart.element, { clientX: 400, clientY: 200 })
                expect(getChartTooltip()).not.toBeNull()
            })
            fireEvent.click(chart.element)
        } else {
            fireEvent.click((await screen.findAllByTitle('Show more'))[0])
            fireEvent.click((await screen.findAllByText('Trace trace-0-'))[0])
        }
        const drawer = traceDrawerLogic({ listId: 'clusters' })
        await waitFor(() => expect(drawer.values.openTraceId).toBe('trace-0-0'))
        expect(drawer.values.rows.map((row) => row.traceId)).toEqual(['trace-0-0', 'trace-0-1'])
        expect(drawer.values.nextTrace?.traceId).toBe('trace-0-1')
        expect(query.mock.calls.some(([sql]) => String(sql).includes('SELECT DISTINCT'))).toBe(false)
    })

    it('shows setup only while disabled and a separate waiting page after enabling', async () => {
        render(
            <ProductEmptyStateGate emptyState={clustersEmptyState}>
                <div>Previous clusters</div>
            </ProductEmptyStateGate>
        )
        expect(await screen.findByText('Enable Patterns')).toBeVisible()
        expect(screen.queryByText(/Configurations/)).not.toBeInTheDocument()
        fireEvent.click(await screen.findByText('Enable Patterns'))
        await waitFor(() => expect(config.enabled).toBe(true))
        expect(await screen.findByText('No patterns yet')).toBeVisible()
        expect(screen.queryByText('Find the patterns in how people use your AI')).not.toBeInTheDocument()
        expect(screen.queryByText('Clusters, once your traces are grouped')).not.toBeInTheDocument()
        expect(screen.queryByText('Enable Patterns')).not.toBeInTheDocument()
        expect(await screen.findByText('Manage configurations')).toBeVisible()
        fireEvent.click(screen.getByLabelText('Patterns enabled'))
        expect(await screen.findByText('Enable Patterns')).toBeVisible()
        expect(screen.queryByText(/Configurations/)).not.toBeInTheDocument()
        expect(screen.queryByText('No patterns yet')).not.toBeInTheDocument()
    })

    it.each([false, true])('shows previous clusters when enabled=%s', async (enabled) => {
        config.enabled = enabled
        query.mockResolvedValue({ results: [[1]] })
        render(
            <ProductEmptyStateGate emptyState={clustersEmptyState}>
                <div>Previous clusters</div>
            </ProductEmptyStateGate>
        )
        expect(await screen.findByText('Previous clusters')).toBeVisible()
        expect(screen.queryByText('Enable Patterns')).not.toBeInTheDocument()
        expect(screen.queryByText('Waiting for your first clusters')).not.toBeInTheDocument()
    })
})
