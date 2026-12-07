import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { NEW_QUERY_STARTED_ERROR_MESSAGE } from 'lib/utils/kea-logic-builders'
import { teamLogic } from 'scenes/teamLogic'

import { ProductIntentContext, ProductKey } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

import { metricsQueryCreate, metricsSamplesCreate, metricsNamesRetrieve } from 'products/metrics/frontend/generated/api'
import type { _MetricEventSampleApi } from 'products/metrics/frontend/generated/api.schemas'

import { metricsDashboardImportLogic } from '../dashboardImport/metricsDashboardImportLogic'
import { metricsSceneLogic } from '../metricsSceneLogic'
import { metricsSamplesLogic } from './metricsSamplesLogic'
import { metricsStarterDashboardLogic } from './metricsStarterDashboardLogic'
import { metricsUsageTrackingLogic } from './metricsUsageTrackingLogic'
import { metricsViewerLogic } from './metricsViewerLogic'

jest.mock('posthog-js')

jest.mock('products/metrics/frontend/generated/api', () => ({
    ...jest.requireActual('products/metrics/frontend/generated/api'),
    metricsNamesRetrieve: jest.fn(),
    metricsQueryCreate: jest.fn(),
    metricsSamplesCreate: jest.fn(),
    metricsCharacterizeCreate: jest.fn(),
}))

// Sentinel strings that stand in for customer data — no capture call may ever contain them.
const SECRET_METRIC = 'customer_secret_metric'
const SECRET_LABEL = 'customer-secret-service'
const SECRET_ATTR_VALUE = 'customer-secret-endpoint'

const SAMPLE: _MetricEventSampleApi = {
    timestamp: '2026-07-09T05:46:28.132600+00:00',
    metric_name: SECRET_METRIC,
    metric_type: 'histogram',
    value: 970.97,
    count: 24,
    unit: 'ms',
    aggregation_temporality: 'cumulative',
    is_monotonic: false,
    service_name: SECRET_LABEL,
    trace_id: '4EE9645D1C55A19919C83FDD657C88A4',
    span_id: 'F068A584A45A5EDA',
    attributes: { endpoint: SECRET_ATTR_VALUE },
    resource_attributes: { 'service.name': SECRET_LABEL },
}

const TRACELESS_SAMPLE = { ...SAMPLE, trace_id: '', span_id: '', attributes: {}, resource_attributes: {} }

const captures = (event: string): any[][] =>
    (posthog.capture as jest.Mock).mock.calls.filter(([name]) => name === event)

const allCapturedProperties = (): string => JSON.stringify((posthog.capture as jest.Mock).mock.calls)

describe('metricsUsageTrackingLogic', () => {
    let logic: ReturnType<typeof metricsUsageTrackingLogic.build>

    beforeEach(() => {
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT,
            resource_access_control: {
                ...window.POSTHOG_APP_CONTEXT?.resource_access_control,
                [AccessControlResourceType.Metrics]: AccessControlLevel.Viewer,
                [AccessControlResourceType.Insight]: AccessControlLevel.Editor,
            },
        } as AppContext
        initKeaTests()
        jest.mocked(posthog.capture).mockClear()
        jest.mocked(metricsNamesRetrieve).mockReset().mockResolvedValue({ results: [] })
        jest.mocked(metricsQueryCreate).mockReset().mockResolvedValue({ results: [] })
        jest.mocked(metricsSamplesCreate).mockReset().mockResolvedValue({ results: [] })
        logic = metricsUsageTrackingLogic()
        logic.mount()
    })

    afterEach(() => {
        logic?.unmount()
    })

    // The whole point of this logic is the action -> event mapping; a renamed or disconnected
    // source action silently kills the dashboard tile that reads the event.
    it.each([
        ['metrics tab changed', () => metricsSceneLogic.actions.setActiveTab('alerts'), { tab: 'alerts' }],
        [
            'metrics viewer aggregation changed',
            () => metricsViewerLogic.actions.setAggregation('p95'),
            { aggregation: 'p95' },
        ],
        [
            'metrics viewer range function changed',
            () => metricsViewerLogic.actions.setRangeFunction('rate'),
            { range_function: 'rate' },
        ],
        ['metrics viewer live toggled', () => metricsViewerLogic.actions.setLiveRefresh(true), { enabled: true }],
        [
            'metrics viewer display type changed',
            () => metricsViewerLogic.actions.setDisplayType('stat'),
            { display_type: 'stat' },
        ],
        [
            'metrics viewer value reducer changed',
            () => metricsViewerLogic.actions.setReduce('mean'),
            { reduce: 'mean', display_type: 'line' },
        ],
        [
            'metrics viewer stat good direction changed',
            () => metricsViewerLogic.actions.setStatGoodDirection('down'),
            { good_direction: 'down' },
        ],
        [
            'metrics viewer date range changed',
            () => metricsViewerLogic.actions.setDateFrom('-24h'),
            { date_from: '-24h' },
        ],
        [
            'metrics viewer group by changed',
            () => metricsViewerLogic.actions.setGroupByKeys(['service.name', 'env']),
            { group_by_count: 2 },
        ],
        [
            'metrics samples panel tab changed',
            () => metricsSamplesLogic.actions.setActiveTab('samples'),
            { tab: 'samples' },
        ],
        [
            'metrics add to dashboard clicked',
            () => metricsViewerLogic.actions.addToDashboard(),
            { aggregation: null, range_function: null, clause_count: 1, has_formula: false },
        ],
        [
            // Reports the aggregation persisted on the insight, not the viewer's
            // current one — those diverge when the user changes the aggregation
            // while the save request is in flight (viewer state here has none).
            'metrics insight saved',
            () =>
                metricsViewerLogic.actions.saveAsInsightSuccess(
                    {
                        short_id: 'abc123',
                        query: { kind: 'MetricsQuery', clauses: [{ name: 'a', aggregation: 'quantile' }] },
                    } as any,
                    {} as any
                ),
            { aggregation: 'p95', range_function: null, clause_count: 1, has_formula: false },
        ],
        [
            'metrics dashboard import opened',
            () => metricsDashboardImportLogic.actions.openImportModal('screenshot'),
            { source: 'screenshot', step: 'input' },
        ],
        [
            'metrics dashboard import start failed',
            () => metricsDashboardImportLogic.actions.startImportFailure('Paste the Grafana dashboard JSON.', 400),
            { source: 'grafana', status_code: 400 },
        ],
        [
            'metrics starter dashboard created',
            () =>
                metricsStarterDashboardLogic.actions.createDashboardSuccess(
                    { id: 42, name: 'Billing' } as any,
                    'Dashboard "Billing" created, but only 1 of 2 insights could be added'
                ),
            { partial: true },
        ],
    ])('%s fires with enum/count properties only', (event, dispatch, expectedProperties) => {
        dispatch()
        expect(captures(event)).toEqual([[event, expectedProperties]])
    })

    it('filter changes report the applied filter count, never keys or values', () => {
        metricsViewerLogic.actions.setFilterGroup({
            type: 'AND',
            values: [
                {
                    type: 'AND',
                    values: [
                        { type: 'metric_attribute', key: 'endpoint', operator: 'exact', value: [SECRET_ATTR_VALUE] },
                    ],
                },
            ],
        } as any)
        expect(captures('metrics viewer attribute filter changed')).toEqual([
            ['metrics viewer attribute filter changed', { filter_count: 1 }],
        ])
        expect(allCapturedProperties()).not.toContain(SECRET_ATTR_VALUE)
    })

    it('selecting a metric fires without the metric name; clearing it fires nothing', () => {
        metricsViewerLogic.actions.setMetricName(SECRET_METRIC)
        expect(captures('metrics viewer metric selected')).toHaveLength(1)
        expect(allCapturedProperties()).not.toContain(SECRET_METRIC)

        metricsViewerLogic.actions.setMetricName('')
        expect(captures('metrics viewer metric selected')).toHaveLength(1)
    })

    // Restoring a shared /metrics link replays the viewer setters; counting those dispatches
    // as interactions would inflate the usage tiles on every link open or refresh.
    it('a URL restore captures no viewer interactions', async () => {
        metricsViewerLogic.actions.setDisplayType('heatmap')
        jest.mocked(posthog.capture).mockClear()
        await expectLogic(logic, () => {
            router.actions.push('/metrics', {
                metricName: SECRET_METRIC,
                aggregation: 'p95',
                rangeFunction: 'rate',
                dateFrom: '-24h',
                groupBy: '["env"]',
            })
        }).toFinishAllListeners()

        expect(captures('metrics viewer metric selected')).toHaveLength(0)
        expect(captures('metrics viewer aggregation changed')).toHaveLength(0)
        expect(captures('metrics viewer range function changed')).toHaveLength(0)
        expect(captures('metrics viewer date range changed')).toHaveLength(0)
        expect(captures('metrics viewer group by changed')).toHaveLength(0)
        expect(captures('metrics viewer display type changed')).toHaveLength(0)
    })

    it('query completed reports shape counts and timing, never series labels', async () => {
        jest.mocked(metricsQueryCreate).mockResolvedValue({
            results: [
                {
                    labels: { 'service.name': SECRET_LABEL },
                    points: [
                        { time: '2026-07-09T00:00:00Z', value: 1 },
                        { time: '2026-07-09T00:01:00Z', value: 2 },
                    ],
                },
                { labels: {}, points: [{ time: '2026-07-09T00:00:00Z', value: 3 }] },
            ],
        } as any)
        metricsViewerLogic.actions.setMetricName(SECRET_METRIC)
        // A series row with no metric is not part of the request.
        metricsViewerLogic.actions.addClause()
        metricsViewerLogic.actions.fetchQueryResults({})
        await expectLogic(metricsViewerLogic).toDispatchActions(['fetchQueryResultsSuccess'])

        expect(captures('metrics query completed')).toEqual([
            [
                'metrics query completed',
                {
                    series_count: 2,
                    point_count: 3,
                    load_ms: expect.any(Number),
                    aggregation: null,
                    range_function: null,
                    has_group_by: false,
                    has_filters: false,
                    date_from: '-1h',
                    clause_count: 1,
                    has_formula: false,
                    is_derived: false,
                },
            ],
        ])
        expect(allCapturedProperties()).not.toContain(SECRET_LABEL)
    })

    // The loader dispatches a success with [] before any metric is picked (initial mount) —
    // counting those would swamp the query-health tiles with empty no-op "queries".
    it('the empty-name initial query success is not a completed query', async () => {
        metricsViewerLogic.actions.fetchQueryResults({})
        await expectLogic(metricsViewerLogic).toDispatchActions(['fetchQueryResultsSuccess'])
        expect(captures('metrics query completed')).toHaveLength(0)
    })

    it('query failed captures a status class, never the error message', () => {
        metricsViewerLogic.actions.fetchQueryResultsFailure(`Invalid regex in ${SECRET_METRIC}{`, { status: 400 })
        expect(captures('metrics query failed')).toEqual([['metrics query failed', { error_type: 'http_400' }]])
        expect(allCapturedProperties()).not.toContain(SECRET_METRIC)
    })

    it('a superseded (aborted) query is not a failure', () => {
        metricsViewerLogic.actions.fetchQueryResultsFailure(
            NEW_QUERY_STARTED_ERROR_MESSAGE,
            new DOMException(NEW_QUERY_STARTED_ERROR_MESSAGE, 'AbortError')
        )
        expect(captures('metrics query failed')).toHaveLength(0)
    })

    it('samples loaded reports count and trace coverage, never attribute values', async () => {
        jest.mocked(metricsSamplesCreate).mockResolvedValue({
            results: [SAMPLE, SAMPLE, SAMPLE, TRACELESS_SAMPLE],
        } as any)
        metricsViewerLogic.actions.setMetricName(SECRET_METRIC)
        metricsSamplesLogic.actions.setActiveTab('samples')
        await expectLogic(metricsSamplesLogic).toDispatchActions(['loadSamplesSuccess'])

        expect(captures('metrics samples loaded')).toEqual([
            ['metrics samples loaded', { sample_count: 4, trace_coverage: 75 }],
        ])
        expect(allCapturedProperties()).not.toContain(SECRET_ATTR_VALUE)
    })

    it.each([
        [
            'metrics sample row expanded',
            (sample: typeof SAMPLE) => logic.actions.sampleRowExpanded(sample),
            SAMPLE,
            { attribute_count: 2, has_trace: true },
        ],
        [
            'metrics sample row expanded',
            (sample: typeof SAMPLE) => logic.actions.sampleRowExpanded(sample),
            TRACELESS_SAMPLE,
            { attribute_count: 0, has_trace: false },
        ],
        [
            'metrics trace pivot clicked',
            (sample: typeof SAMPLE) => logic.actions.tracePivotClicked(sample),
            SAMPLE,
            { has_span_id: true },
        ],
        [
            'metrics trace pivot clicked',
            (sample: typeof SAMPLE) => logic.actions.tracePivotClicked(sample),
            TRACELESS_SAMPLE,
            { has_span_id: false },
        ],
    ])('%s reports derived booleans/counts only', (event, dispatch, sample, expectedProperties) => {
        dispatch(sample)
        expect(captures(event)).toEqual([[event, expectedProperties]])
        expect(allCapturedProperties()).not.toContain(SECRET_ATTR_VALUE)
    })

    // teamLogic is mounted via connect once `logic` mounts, so its actionCreators are available here.
    const viewerQueryIntent = (): any =>
        teamLogic.actionCreators.addProductIntent({
            product_type: ProductKey.METRICS,
            intent_context: ProductIntentContext.METRICS_VIEWER_QUERY_RUN,
        })

    // The intent feeds the growth team's activation funnel; losing the dedupe guard would
    // instead spam the product-intent API on every 15s live-refresh poll.
    it('the first real query success records a product intent, once per mount', async () => {
        metricsViewerLogic.actions.setMetricName(SECRET_METRIC)
        await expectLogic(logic, () => {
            metricsViewerLogic.actions.fetchQueryResults({})
        }).toDispatchActions([viewerQueryIntent()])

        // Live refresh re-runs the same query; the intent must not fire again.
        await expectLogic(logic, () => {
            metricsViewerLogic.actions.fetchQueryResults({})
        }).toNotHaveDispatchedActions([viewerQueryIntent()])
    })

    // Derived series come from spans and logs, so they must not count as metrics activation.
    it('a query of only derived series records the derived intent instead of the viewer intent', async () => {
        const derivedQueryIntent = teamLogic.actionCreators.addProductIntent({
            product_type: ProductKey.METRICS,
            intent_context: ProductIntentContext.METRICS_DERIVED_QUERY_RUN,
        })
        metricsViewerLogic.actions.setMetricName('posthog.derived.spans.requests')
        await expectLogic(logic, () => {
            metricsViewerLogic.actions.fetchQueryResults({})
        })
            .toDispatchActions([derivedQueryIntent])
            .toNotHaveDispatchedActions([viewerQueryIntent()])

        expect(captures('metrics query completed')[0][1]).toMatchObject({ is_derived: true })
    })

    it('the empty-name initial query success records no product intent', async () => {
        await expectLogic(logic, () => {
            metricsViewerLogic.actions.fetchQueryResults({})
        }).toNotHaveDispatchedActions([viewerQueryIntent()])
    })
})
