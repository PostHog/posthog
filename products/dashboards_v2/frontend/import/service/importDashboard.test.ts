import { exportDocument, tileDocument } from '../../dashboard/actions/dashboardJson'
import { MAX_TILE_ROWS } from '../../dashboard/document/dashboardSchema'
import type { Tile } from '../../dashboard/document/dashboardTypes'
import { allTiles } from '../../dashboard/document/tileTree'
import { validateDashboard } from '../../dashboard/document/validateDashboard'
import { TIME_FILTER_SPEC, timeFilter } from '../../filters/time/timeFilterSpec'
import { variableFilterSpec } from '../../filters/variable/variableFilterSpec'
import { DEFAULT_PANELS } from '../../panels/defaultPanels'
import { ownTime } from '../../query/panelFilters'
import { type ImportResult, importDashboard } from './importDashboard'
import { grafanaClassic, grafanaV2, newRelic } from './importDashboard.fixtures'

function imported(input: unknown, prefix = ''): ImportResult {
    const result = importDashboard(prefix + JSON.stringify(input))
    if ('error' in result) {
        throw new Error(result.error)
    }
    return result
}

function tilesOf(tiles: Tile[]): Tile[] {
    return tiles.flatMap((tile) =>
        tile.panel.type === 'section' ? [tile, ...tilesOf((tile.panel as any).tiles)] : [tile]
    )
}

function byTitle(result: ImportResult): Record<string, any> {
    const all = result.dashboard.tabs.flatMap((tab) => ('tiles' in tab ? tilesOf(tab.tiles) : []))
    return Object.fromEntries(all.map((tile) => [(tile.panel as any).title, tile]))
}

function statuses(result: ImportResult): Record<string, string> {
    return Object.fromEntries(result.report.tiles.map((tile) => [tile.title, tile.status]))
}

describe('importDashboard', () => {
    test.each([
        ['Grafana', grafanaClassic, 'grafana'],
        ['Grafana 12', grafanaV2, 'grafana-v2'],
        ['New Relic', newRelic, 'newrelic'],
    ])('turns a %s export into a valid board', (_name, input, source) => {
        const result = imported(input, 'Exported dashboard ')
        expect(result.report.source).toBe(source)
        expect(validateDashboard(result.dashboard, DEFAULT_PANELS, [TIME_FILTER_SPEC, variableFilterSpec()])).toEqual(
            []
        )
    })

    it('opens a dashboards v2 export of a board or of one tile as the board it came from', () => {
        const { dashboard } = imported(grafanaClassic)
        expect(imported(exportDocument(dashboard))).toEqual({
            dashboard,
            report: expect.objectContaining({ source: 'dashboards-v2' }),
        })
        const tile = allTiles(dashboard).find((t) => t.panel.type !== 'section')!
        const single = imported(tileDocument(dashboard, tile.id)).dashboard
        expect(allTiles(single)).toEqual([{ ...tile, place: { ...tile.place, x: 0, y: 0 } }])
    })

    it('opens an export whose tiles show a shared panel, or sit under a tab id they also use', () => {
        const tile = (id: string, x: number): any => ({ id, place: { x, y: 0, w: 6, h: 6 }, panel: { ref: 'note' } })
        const { dashboard } = imported({
            version: 2,
            title: 'Shared',
            panels: { note: { type: 'markdown', title: 'Note', config: { text: 'hi' } } },
            tabs: [{ id: 'tab', title: 'Tab', tiles: [tile('main', 0), tile('other', 6)] }],
        })
        expect(imported(exportDocument(dashboard)).dashboard).toEqual(dashboard)
        expect(allTiles(imported(tileDocument(dashboard, 'main')).dashboard).map((each) => each.id)).toEqual(['main'])
    })

    it("opens a board that uses the host's own panel type", () => {
        const custom = { ...DEFAULT_PANELS[1], type: 'custom' }
        const document = {
            version: 2,
            title: 'Custom',
            tabs: [
                {
                    id: 'tab',
                    title: 'Tab',
                    tiles: [
                        {
                            id: 'a',
                            place: { x: 0, y: 0, w: 6, h: 6 },
                            panel: { type: 'custom', config: { text: 'hi' } },
                        },
                    ],
                },
            ],
        }
        expect(importDashboard(JSON.stringify(document))).toEqual({ error: expect.stringContaining('custom') })
        expect(importDashboard(JSON.stringify(document), undefined, [...DEFAULT_PANELS, custom])).toHaveProperty(
            'dashboard'
        )
    })

    it('skips text copied around the JSON', () => {
        const text = '```json\n' + JSON.stringify(grafanaClassic) + '\n```\nThanks'
        expect(importDashboard(text)).toHaveProperty('report.source', 'grafana')
    })

    it('shortens a tile taller than a board allows, so a tall widget does not fail the whole import', () => {
        const [page] = newRelic.pages
        const tall = { ...page.widgets[0], layout: { column: 1, row: 1, width: 3, height: 40 } }
        const { dashboard } = imported({ ...newRelic, pages: [{ ...page, widgets: [tall] }] })
        expect(allTiles(dashboard).map((tile) => tile.place.h)).toEqual([MAX_TILE_ROWS])
    })

    it('drops what an export file should not carry: the viewer access level and unknown keys', () => {
        const document = {
            ...exportDocument(imported(grafanaClassic).dashboard),
            user_access_level: 'manager',
            extra: 1,
        }
        expect(imported(document).dashboard).not.toHaveProperty('user_access_level')
        expect(imported(document).dashboard).not.toHaveProperty('extra')
    })

    test.each([
        ['from another version', (doc: any) => ({ ...doc, version: 1 }), 'version'],
        [
            'with a tile whose shared panel is missing',
            (doc: any) => ({
                ...doc,
                tabs: [{ ...doc.tabs[0], tiles: [{ ...doc.tabs[0].tiles[0], panel: { ref: 'gone' } }] }],
            }),
            'gone',
        ],
    ])('names the problem with a dashboards v2 export %s', (_name, change, expected) => {
        const result = importDashboard(JSON.stringify(change(exportDocument(imported(grafanaClassic).dashboard))))
        expect(result).toEqual({ error: expect.stringContaining(expected) })
    })

    test.each([
        ['not JSON', 'dashboard', "This isn't JSON"],
        ['JSON of another tool', '{"widgets": []}', "doesn't look like"],
        [
            'a board too large to save',
            JSON.stringify({ panels: [{ type: 'text', title: 'Notes', options: { content: 'é'.repeat(200_000) } }] }),
            'too large to save',
        ],
        [
            'a null character',
            JSON.stringify({ panels: [{ type: 'text', title: 'Notes', options: { content: 'a\u0000b' } }] }),
            "can't be saved",
        ],
        [
            'an unpaired surrogate',
            JSON.stringify({ panels: [{ type: 'text', title: 'Notes', options: { content: 'a\ud800b' } }] }),
            "can't be saved",
        ],
        [
            'values nested too deeply to check',
            `{"version":2,"title":"T","junk":${'['.repeat(5000)}${']'.repeat(5000)},"tabs":[{"id":"tab","title":"Tab","tiles":[{"id":"a","place":{"x":0,"y":0,"w":6,"h":6},"panel":{"type":"markdown","config":{"text":"hi"},"deep":${'['.repeat(5000)}${']'.repeat(5000)}}}]}]}`,
            'nested too deeply',
        ],
        ['a malformed export', JSON.stringify({ templating: { list: {} }, panels: [] }), "isn't in the shape"],
    ])('explains input it can not read: %s', (_name, text, error) => {
        expect(importDashboard(text)).toEqual({ error: expect.stringContaining(error) })
    })

    it('maps a classic Grafana board: rows, panel types, PromQL, LogQL and variables', () => {
        const result = imported(grafanaClassic)
        const tiles = byTitle(result)

        expect(result.dashboard.filters).toEqual([
            timeFilter({ from: 'now-24h', to: 'now' }),
            {
                id: 'variable-region',
                type: 'variable',
                label: 'region',
                config: { name: 'region', source: 'custom', options: ['eu', 'us'], default: { values: ['eu'] } },
            },
        ])
        expect(tiles['Success rate'].panel.config).toEqual({
            query: { language: 'promql', query: 'sum(rate(checkout_ok_total)) / sum(rate(checkout_total))' },
            viz: { type: 'metric', options: { format: 'percentage' } },
        })
        expect(tiles['Requests by route'].panel.config.targets).toEqual([
            {
                refId: 'A',
                query: { language: 'promql', query: 'sum by (route) (rate(http_requests_total{region="$region"}))' },
                legend: '{{route}}',
            },
        ])
        expect(tiles['Error logs'].panel.config.targets).toEqual([
            {
                refId: 'A',
                query: {
                    language: 'logql',
                    query: 'sum by (k8s.pod.name) (count_over_time({k8s.namespace.name="shop"} |= "error" [5m]))',
                },
                legend: '{{k8s.pod.name}}',
            },
        ])
        expect(tiles['Errors'].panel).toMatchObject({ type: 'section' })
        expect(tiles['Errors'].panel.tiles.map((tile: Tile) => (tile.panel as any).title)).toEqual([
            'Errors by code',
            'Error logs',
        ])
        expect(tiles['Database'].panel).toMatchObject({ type: 'section', collapsed: true })
        expect(tiles['Errors by code'].place).toEqual({ x: 0, y: 0, w: 12, h: 14 })
        expect(tiles['Runbook'].panel).toEqual({
            type: 'markdown',
            title: 'Runbook',
            config: { text: 'Page the **checkout** owner.' },
        })
        expect(tiles['Latency'].panel.config.text).toContain('**Not supported yet:** `heatmap`')
        expect(tiles['Slow queries'].panel.config.text).toContain('SELECT query FROM slow_log')

        expect(statuses(result)).toEqual({
            'Success rate': 'mapped',
            'Requests by route': 'mapped',
            'Errors by code': 'mapped',
            'Error logs': 'mapped',
            'Slow queries': 'unsupported',
            Latency: 'unsupported',
            Runbook: 'mapped',
        })
        expect(result.report.requires).toEqual({
            events: [],
            properties: [],
            metrics: [
                'checkout_ok_total',
                'checkout_total',
                'db_latency_bucket',
                'http_errors_total',
                'http_requests_total',
            ],
            logStreams: ['{k8s.namespace.name="shop"}'],
        })
        expect(result.report.variables).toEqual([{ name: 'region', kind: 'custom', value: 'eu', filter: true }])
        expect(result.report.notes).toEqual([expect.stringContaining('30s'), expect.stringContaining('utc')])
    })

    it('maps Grafana 12 tabs, collapsed rows and multi-value variables, and flags MetricsQL', () => {
        const result = imported(grafanaV2)
        const tiles = byTitle(result)

        expect(result.dashboard.tabs.map((tab) => tab.title)).toEqual(['Overview', 'Details'])
        expect(tiles['Queue depth'].panel.config.targets[0].query.query).toBe('sum(queue_depth{service=~"$service"})')
        expect(tiles['Lag'].panel).toMatchObject({ type: 'section', collapsed: true })
        expect(tiles['Lag spread'].panel.config.targets[0].query.query).toBe(
            'quantiles("p", 0.5, 0.9, max_over_time(queue_lag_seconds))'
        )
        expect(result.report.tiles.find((tile) => tile.title === 'Lag spread')).toMatchObject({
            status: 'partial',
            reasons: [expect.stringContaining('quantiles()')],
        })
        expect(statuses(result)['Worker logs']).toBe('unsupported')
        expect(result.dashboard.filters?.[1]).toMatchObject({
            type: 'variable',
            config: { name: 'service', multi: true, default: { values: ['worker-a', 'worker-b'] } },
        })
    })

    const panelWith = (overrides: Record<string, any>): Record<string, any> => ({
        type: 'timeseries',
        title: 'P',
        gridPos: { x: 0, y: 0, w: 12, h: 8 },
        datasource: { type: 'prometheus', uid: 'prom' },
        ...overrides,
    })
    const host = { name: 'host', type: 'custom', multi: true, current: { value: ['a.example.com'] } }

    test.each([
        [
            'a PromQL label inequality stays PromQL',
            panelWith({ datasource: null, targets: [{ refId: 'A', expr: 'requests_total{status!="200"}' }] }),
            { language: 'promql', query: 'requests_total{status!="200"}' },
            'mapped',
        ],
        [
            'a variable stays in PromQL for the runner to fill from its filter',
            panelWith({ targets: [{ refId: 'A', expr: 'up{instance=~"$host"}' }] }),
            { language: 'promql', query: 'up{instance=~"$host"}' },
            'mapped',
        ],
        [
            'a LogQL range macro gets a fixed window',
            panelWith({
                datasource: { type: 'loki', uid: 'loki' },
                targets: [{ refId: 'A', expr: 'rate({app="x"} |= "by (pod)" [$__auto])' }],
            }),
            { language: 'logql', query: 'rate({service_name="x"} |= "by (pod)" [1m])' },
            'partial',
        ],
        [
            "a percent stat is scaled to the stat's fraction",
            panelWith({
                type: 'stat',
                fieldConfig: { defaults: { unit: 'percent' } },
                targets: [{ refId: 'A', expr: 'cpu_pct' }],
            }),
            { language: 'promql', query: '(cpu_pct) / 100' },
            'mapped',
        ],
        [
            'a mean reducer is reported',
            panelWith({ type: 'stat', options: { reduceOptions: { calcs: ['mean'] } }, targets: [{ expr: 'up' }] }),
            { language: 'promql', query: 'up' },
            'partial',
        ],
        [
            'transformations are reported',
            panelWith({ transformations: [{ id: 'calculateField' }], targets: [{ expr: 'up' }] }),
            { language: 'promql', query: 'up' },
            'partial',
        ],
    ])('%s', (_name, panel, query, status) => {
        const result = imported({ title: 'T', templating: { list: [host] }, panels: [panel] })
        expect(byTitle(result)['P'].panel.config.query).toEqual(query)
        expect(result.report.tiles[0].status).toBe(status)
    })

    it('requires metrics named by __name__, and keeps a query that would close the note fence inside it', () => {
        const result = imported({
            title: 'T',
            time: { from: '11/25/2026', to: 'now' },
            panels: [
                panelWith({ targets: [{ expr: '{__name__="requests_total"}' }] }),
                panelWith({
                    title: 'SQL',
                    datasource: { type: 'grafana-postgresql-datasource' },
                    targets: [{ rawSql: 'SELECT 1\n```\n# injected' }],
                }),
            ],
        })
        expect(result.report.requires.metrics).toEqual(['requests_total'])
        expect(byTitle(result)['SQL'].panel.config.text).toContain('````sql\n-- A')
        expect(result.dashboard.filters).toEqual([timeFilter()])
    })

    it('keeps refIds unique when shortening them to the board limit', () => {
        const long = 'r'.repeat(250)
        const result = imported({
            title: 'T',
            panels: [
                panelWith({
                    targets: [
                        { refId: `${long}1`, expr: 'up' },
                        { refId: `${long}2`, expr: 'down' },
                    ],
                }),
            ],
        })
        expect(validateDashboard(result.dashboard, DEFAULT_PANELS, [TIME_FILTER_SPEC, variableFilterSpec()])).toEqual(
            []
        )
    })

    test.each([
        ['prometheus', '{' + '"a\\'.repeat(60000)],
        ['prometheus', "'a\\".repeat(60000)],
        ['loki', '{' + '"a\\'.repeat(60000) + ' by ('],
        ['prometheus', '${'.repeat(64000)],
    ])('imports a %s query of unclosed quotes or variables without rescanning it', (type, expr) => {
        const result = imported({
            title: 'T',
            panels: [panelWith({ datasource: { type, uid: type }, targets: [{ refId: 'A', expr }] })],
        })
        expect(result.report.tiles).toHaveLength(1)
    })

    it('reads a bounded number of targets from a panel', () => {
        const targets = Array.from({ length: 500 }, (_, i) => ({ refId: `q${i}`, expr: 'up' }))
        const result = imported({ title: 'T', panels: [panelWith({ targets })] })
        expect(result.report.queries.total).toBe(104)
        expect(result.report.tiles[0].reasons).toContain('Only the first 104 of its 500 queries are read.')
    })

    it('reads plugin identifiers from a v2alpha1 export', () => {
        const result = imported({
            elements: {
                p: {
                    kind: 'Panel',
                    spec: {
                        title: 'P',
                        vizConfig: { kind: 'timeseries', spec: {} },
                        data: {
                            spec: {
                                queries: [
                                    { spec: { refId: 'A', query: { kind: 'prometheus', spec: { expr: 'up' } } } },
                                ],
                            },
                        },
                    },
                },
            },
            layout: { kind: 'GridLayout', spec: { items: [{ spec: { element: { name: 'p' }, width: 12 } }] } },
        })
        expect(statuses(result)).toEqual({ P: 'mapped' })
    })

    it('maps a New Relic board: pages, layout, NRQL, time ranges and fallbacks', () => {
        const result = imported(newRelic)
        const tiles = byTitle(result)

        expect(result.dashboard.tabs.map((tab) => tab.title)).toEqual(['Orders', 'Refunds'])
        expect(result.dashboard.filters).toEqual([timeFilter({ from: 'now-1w', to: 'now' })])
        expect(tiles['Buyers'].place).toEqual({ x: 6, y: 0, w: 18, h: 15 })
        expect(tiles['Orders'].panel.config).toEqual({
            query: {
                language: 'hogql',
                query: "select count() as count from events where event = 'OrderPlaced' and {filters}",
            },
            viz: { type: 'metric' },
        })
        expect(tiles['Orders by plan'].panel.config.viz).toEqual({ type: 'bar', options: { stack: true } })
        expect(ownTime(tiles['Last half hour'].panel.config.filterOverrides)).toEqual({ from: 'now-30m', to: 'now' })
        expect(ownTime(tiles['Orders'].panel.config.filterOverrides)).toBeUndefined()
        expect(tiles['Host CPU'].panel.config.text).toContain('FROM Metric')

        expect(statuses(result)).toEqual({
            Orders: 'mapped',
            Buyers: 'mapped',
            'Orders by plan': 'mapped',
            'Plan mix': 'unsupported',
            'Last half hour': 'mapped',
            '': 'mapped',
            'Refund rate': 'partial',
            'Host CPU': 'unsupported',
            'Checkout funnel': 'unsupported',
        })
        expect(result.report.queries).toEqual({ total: 9, translated: 5 })
        expect(result.report.requires).toMatchObject({
            events: ['OrderPlaced'],
            properties: ['plan', 'refunded', 'userId'],
        })
        expect(JSON.stringify(result.dashboard)).not.toContain('1234567')
    })

    test.each([
        [
            'New Relic widget',
            {
                name: 'Odd',
                pages: [
                    {
                        name: 'Page',
                        widgets: [
                            {
                                title: 'Odd',
                                visualization: { id: '__proto__' },
                                rawConfiguration: {
                                    nrqlQueries: [{ query: 'SELECT count(*) FROM OrderPlaced TIMESERIES' }],
                                },
                            },
                        ],
                    },
                ],
            },
        ],
        [
            'Grafana panel',
            { title: 'Odd', panels: [{ type: '__proto__', title: 'Odd', targets: [{ refId: 'A', expr: 'up' }] }] },
        ],
    ])('keeps a %s whose type is named like an object property as a note', (_name, input) => {
        expect(statuses(imported(input))).toEqual({ Odd: 'unsupported' })
    })

    it('leaves a New Relic query out when its SQL is longer than a board query can be', () => {
        const values = Array.from({ length: 30000 }, (_, i) => `'value-${i}'`).join(', ')
        const widget = {
            title: 'Huge',
            visualization: { id: 'viz.line' },
            rawConfiguration: {
                nrqlQueries: [
                    { query: `SELECT count(*) FROM OrderPlaced WHERE plan IN (${values}) TIMESERIES` },
                    { query: 'SELECT count(*) FROM OrderPlaced TIMESERIES' },
                ],
            },
        }
        const result = imported({ name: 'Huge', pages: [{ name: 'Page', widgets: [widget] }] })

        expect(byTitle(result)['Huge'].panel.config.query.query).not.toContain('value-0')
        expect(result.report.tiles[0]).toMatchObject({
            status: 'partial',
            reasons: [expect.stringContaining('too long'), expect.stringContaining('1 of its 2 queries')],
        })
    })

    it('keeps markdown in a New Relic visualization id out of the note heading', () => {
        const widget = { title: 'Odd', visualization: { id: 'viz.x\n```\n# Injected' }, rawConfiguration: {} }
        const result = imported({ name: 'Odd', pages: [{ name: 'Page', widgets: [widget] }] })

        expect(byTitle(result)['Odd'].panel.config.text).toContain('**Not supported yet:** `viz.x # Injected`')
    })

    it('gives each column of a New Relic line chart its own query and leaves out a query with another time range', () => {
        const widget = {
            title: 'Latency',
            visualization: { id: 'viz.line' },
            rawConfiguration: {
                nrqlQueries: [
                    { query: 'SELECT percentile(latencyMs, 50, 95) FROM OrderPlaced TIMESERIES SINCE 1 day ago' },
                    { query: 'SELECT count(*) FROM OrderPlaced TIMESERIES SINCE 1 week ago' },
                ],
            },
        }
        const result = imported({ name: 'Latency', pages: [{ name: 'Page', widgets: [widget] }] })
        const queries = byTitle(result)['Latency'].panel.config.targets.map((target: any) => target.query.query)

        expect(queries).toEqual([expect.stringContaining('as p50 from'), expect.stringContaining('as p95 from')])
        expect(result.report.tiles[0]).toMatchObject({
            status: 'partial',
            reasons: [expect.stringContaining('different time range'), expect.stringContaining('1 of its 2 queries')],
        })
    })
})
