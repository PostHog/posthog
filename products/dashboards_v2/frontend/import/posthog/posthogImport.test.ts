import querySchema from '~/queries/schema.json'

import { validateDashboard } from '../../dashboard/document/validateDashboard'
import { TIME_FILTER_SPEC } from '../../filters/time/timeFilterSpec'
import { variableFilterSpec } from '../../filters/variable/variableFilterSpec'
import { DEFAULT_PANELS } from '../../panels/defaultPanels'
import { importPostHog } from './posthogImport'

const trends = (display?: string): Record<string, unknown> => ({
    kind: 'InsightVizNode',
    source: { kind: 'TrendsQuery', series: [], ...(display ? { trendsFilter: { display } } : {}) },
})

const insightTile = (name: string, query: unknown, sm?: object, extra: object = {}): object => ({
    insight: { name, query },
    layouts: sm ? { sm } : {},
    ...extra,
})

const dashboard = {
    name: 'Growth',
    description: 'Weekly numbers',
    tags: ['team-growth'],
    filters: { date_from: '-1m', properties: [{ key: 'plan', value: 'pro' }] },
    variables: { 'var-1': { variableId: 'var-1', code_name: 'region', value: 'eu' } },
    tiles: [
        insightTile('Signups', trends('BoldNumber'), { x: 0, y: 0, w: 6, h: 5 }),
        insightTile(
            'Funnel',
            { kind: 'InsightVizNode', source: { kind: 'FunnelsQuery', series: [] } },
            {
                x: 6,
                y: 0,
                w: 6,
                h: 5,
            }
        ),
        { text: { body: '## Notes\nRead me' }, layouts: { sm: { x: 0, y: 5, w: 12, h: 2 } } },
        insightTile('Countries', trends('WorldMap')),
        insightTile('Broken', null),
        { button_tile: { url: 'javascript:alert(1)', text: 'Click' }, layouts: {} },
        { widget: { widget_type: 'experiment' }, layouts: {} },
        insightTile('Retention', { kind: 'InsightVizNode', source: { kind: 'RetentionQuery' } }),
    ],
}

describe('importPostHog', () => {
    const convert = (input: unknown): ReturnType<typeof importPostHog> => importPostHog(input, [])
    const { dashboard: board, report } = convert(dashboard)
    const tiles = board.tabs.flatMap((tab) => ('tiles' in tab ? tab.tiles : []))
    const byTitle = Object.fromEntries(
        tiles.map((tile) => [
            (tile.panel as any).title ?? report.tiles.find((reported) => reported.tileId === tile.id)?.title,
            tile,
        ])
    )

    it('makes a valid board that keeps the title, description, tags, date range and variables', () => {
        expect(validateDashboard(board, DEFAULT_PANELS, [TIME_FILTER_SPEC, variableFilterSpec()])).toEqual([])
        expect(board).toMatchObject({ title: 'Growth', description: 'Weekly numbers', tags: ['team-growth'] })
        expect(board.filters).toEqual([
            expect.objectContaining({ type: 'time', config: { default: { from: 'now-1M', to: 'now' } } }),
            expect.objectContaining({ type: 'variable', config: expect.objectContaining({ name: 'region' }) }),
        ])
        expect(report.notes.join(' ')).toContain('property filters')
    })

    it('scales v1 layouts and stacks tiles without one below', () => {
        expect(byTitle.Funnel.place).toEqual({ x: 12, y: 0, w: 12, h: 22 })
        expect(byTitle.Notes.place.y).toBe(22)
        expect(byTitle.Countries.place.y).toBeGreaterThanOrEqual(byTitle.Notes.place.y + byTitle.Notes.place.h)
    })

    it('picks the chart from the query', () => {
        expect(byTitle.Signups.panel.config.viz).toEqual({ type: 'metric' })
        expect(byTitle.Funnel.panel.config.viz).toEqual({ type: 'funnel' })
        expect(byTitle.Countries.panel.config.viz).toEqual({ type: 'world-map' })
    })

    it('reports what it could not convert instead of dropping it', () => {
        expect(Object.fromEntries(report.tiles.map((tile) => [tile.title, tile.status]))).toEqual({
            Signups: 'mapped',
            Funnel: 'mapped',
            Notes: 'mapped',
            Countries: 'mapped',
            Broken: 'unsupported',
            Click: 'unsupported',
            experiment: 'unsupported',
            Retention: 'partial',
        })
    })

    const grouped = (display: string): any =>
        convert({
            name: 'Grouped',
            customization: { group_display: display, groups: { main: { title: 'Main' } } },
            tiles: [
                insightTile('Loose tile', trends(), { x: 0, y: 0, w: 6, h: 4 }),
                insightTile('Grouped tile', trends(), { x: 0, y: 4, w: 6, h: 5 }, { group_key: 'main' }),
            ],
        }).dashboard

    it('turns tile groups into tabs, each starting at the top', () => {
        const board = grouped('tabs')
        expect(board.tabs.map((tab: any) => tab.title)).toEqual(['Main', 'Other tiles'])
        expect(board.tabs[0].tiles[0].place.y).toBe(0)
    })

    it('turns tile groups into sections where the group starts', () => {
        const board = grouped('sections')
        const section = board.tabs[0].tiles.find((tile: any) => tile.panel.type === 'section')
        expect(board.tabs.map((tab: any) => tab.title)).toEqual(['Overview'])
        expect(section).toMatchObject({ place: { y: 17 }, panel: { title: 'Main', tiles: [{ place: { y: 0 } }] } })
    })

    it.each([
        ['https://example.com/a b>\\', '[Go \\<x\\> \\[y\\]](<https://example.com/ab%3E%5C>)'],
        ['/project/1/insights', '[Go \\<x\\> \\[y\\]](</project/1/insights>)'],
        ['//example.com', null],
        ['/\\example.com', null],
        ['data:text/html,x', null],
        ['java\tscript:alert(1)', null],
    ])('converts button %s to %s', (url, markdown) => {
        const { dashboard: board } = convert({
            tiles: [{ button_tile: { url, text: 'Go <x> [y]' }, layouts: {} }],
        })
        const panel = (board.tabs[0] as any).tiles[0].panel
        if (markdown) {
            expect(panel.config.text).toBe(markdown)
        } else {
            expect(JSON.stringify(panel)).not.toContain('](')
        }
    })

    it('leaves out deleted tiles', () => {
        const { report } = convert({
            tiles: [insightTile('Kept', trends()), insightTile('Gone', trends(), undefined, { deleted: true })],
        })
        expect(report.tiles.map((tile) => tile.title)).toEqual(['Kept'])
    })

    const hogql = { kind: 'HogQLQuery', query: 'select 1' }
    const funnel = (funnelVizType: string): object => ({
        kind: 'InsightVizNode',
        source: { kind: 'FunnelsQuery', series: [], funnelsFilter: { funnelVizType } },
    })
    it.each([
        ['a SQL table', { kind: 'DataTableNode', source: hogql }, { type: 'table' }],
        ['a funnel over time', funnel('trends'), { type: 'line' }],
        ['a time to convert funnel', funnel('time_to_convert'), { type: 'bar' }],
        ['a trends scatter plot', trends('ScatterPlot'), null],
        ['a direct warehouse query', { kind: 'DataVisualizationNode', source: { ...hogql, connectionId: 'c' } }, null],
    ])('draws %s as a chart that can show it, or keeps it as a note', (_name, query, viz) => {
        const { dashboard: board } = convert({ tiles: [insightTile('Tile', query)] })
        const panel = (board.tabs[0] as any).tiles[0].panel
        expect(viz ? panel.config.viz : panel.type).toEqual(viz ?? 'markdown')
    })

    it('grows a tile to its chart type minimum size', () => {
        const { dashboard: board } = convert({
            tiles: [insightTile('Small table', trends('ActionsTable'), { x: 0, y: 0, w: 2, h: 2 })],
        })
        expect((board.tabs[0] as any).tiles[0].place).toMatchObject({ w: 6, h: 10 })
    })

    const sqlTile = (name: string, value?: unknown, entry: object = {}): object =>
        insightTile(name, {
            kind: 'DataVisualizationNode',
            source: {
                kind: 'HogQLQuery',
                query: 'select {variables.v}',
                variables: {
                    id: { variableId: 'id', code_name: 'v', ...(value === undefined ? {} : { value }), ...entry },
                },
            },
        })
    const definition = (extra: object): any => ({ id: 'id', name: 'My variable', code_name: 'v', ...extra })
    const set = (value: unknown): object => ({ id: { variableId: 'id', code_name: 'v', value } })

    it.each([
        [
            'a number the dashboard sets',
            { variables: set(10), tiles: [] },
            definition({ type: 'Number', default_value: 1 }),
            { name: 'v', source: 'textbox', valueType: 'number', default: { values: ['10'] } },
        ],
        [
            'a boolean as a true or false list',
            { variables: set(true), tiles: [] },
            definition({ type: 'Boolean' }),
            {
                name: 'v',
                source: 'custom',
                options: ['true', 'false'],
                valueType: 'boolean',
                default: { values: ['true'] },
            },
        ],
        [
            'a multiselect list with its options',
            { variables: set(['eu']), tiles: [] },
            definition({ type: 'List', values: ['eu', 'us', 'asia'], is_multi: true }),
            {
                name: 'v',
                source: 'custom',
                options: ['eu', 'us', 'asia'],
                multi: true,
                default: { values: ['eu'] },
            },
        ],
        [
            'a multiselect list whose options come from a query',
            { variables: set('eu'), tiles: [] },
            definition({ type: 'List', values_query: 'select region from regions', is_multi: true }),
            {
                name: 'v',
                source: 'query',
                query: 'select region from regions',
                multi: true,
                default: { values: ['eu'] },
            },
        ],
        [
            'a list whose options query runs on a warehouse connection, with its fixed options',
            { variables: set('a'), tiles: [] },
            definition({ type: 'List', values: ['a', 'b'], values_query: 'select 1', values_query_connection_id: 'c' }),
            { name: 'v', source: 'custom', options: ['a', 'b'], default: { values: ['a'] } },
        ],
        [
            'a list value that is no longer an option, as an extra option',
            { variables: set('eu'), tiles: [] },
            definition({ type: 'List', values: ['us', 'asia'] }),
            { name: 'v', source: 'custom', options: ['us', 'asia', 'eu'], default: { values: ['eu'] } },
        ],
        [
            'a variable the dashboard set to no value, with no value',
            { variables: { id: { variableId: 'id', code_name: 'v', isNull: true } }, tiles: [sqlTile('A', 'eu')] },
            definition({ type: 'String', default_value: 'us' }),
            { name: 'v', source: 'textbox' },
        ],
        [
            'a variable only a tile names, at the value the tile was saved with',
            { tiles: [sqlTile('A', 'eu')] },
            definition({ type: 'String', default_value: 'us' }),
            { name: 'v', source: 'textbox', default: { values: ['eu'] } },
        ],
        [
            'a variable a tile left unset, at its default',
            { tiles: [sqlTile('A')] },
            definition({ type: 'String', default_value: 'us' }),
            { name: 'v', source: 'textbox', default: { values: ['us'] } },
        ],
        [
            'an empty text the dashboard sets, as an empty value',
            { variables: set(''), tiles: [sqlTile('A', 'eu')] },
            definition({ type: 'String', default_value: 'us' }),
            { name: 'v', source: 'textbox', default: { values: [''] } },
        ],
        [
            'an empty number the dashboard sets, with no value',
            { variables: set(''), tiles: [] },
            definition({ type: 'Number' }),
            { name: 'v', source: 'textbox', valueType: 'number' },
        ],
        [
            'a variable a tile saved with no value, with no value so the tile keeps it',
            { tiles: [sqlTile('A', undefined, { isNull: true })] },
            definition({ type: 'String', default_value: 'us' }),
            { name: 'v', source: 'textbox' },
        ],
        [
            'a list whose options were saved with labels, by their values',
            { variables: set('one'), tiles: [] },
            definition({
                type: 'List',
                values: [
                    { label: 'First', value: 'one' },
                    { label: 'Second', value: 'two' },
                ],
            }),
            { name: 'v', source: 'custom', options: ['one', 'two'], default: { values: ['one'] } },
        ],
        [
            'a variable its tiles saved differently, with no value so each tile keeps its own',
            { tiles: [sqlTile('A', 'eu'), sqlTile('B', 'us')] },
            definition({ type: 'String', default_value: 'asia' }),
            { name: 'v', source: 'textbox' },
        ],
    ])('carries over %s', (_, input, variable, config) => {
        const { dashboard: board } = importPostHog(input, [variable])
        expect(validateDashboard(board, DEFAULT_PANELS, [TIME_FILTER_SPEC, variableFilterSpec()])).toEqual([])
        expect(board.filters?.slice(1)).toEqual([{ id: 'variable-v', type: 'variable', label: 'My variable', config }])
    })

    it('finds a definition by code name when the dashboard saved another ID for it', () => {
        const { dashboard: board } = importPostHog({ variables: set(true), tiles: [] }, [
            definition({ id: 'recreated', type: 'Boolean' }),
        ])
        expect(board.filters?.[1].config).toMatchObject({ source: 'custom', valueType: 'boolean' })
    })

    it('keeps a SQL variable the project no longer has as a text filter at its saved value', () => {
        const { dashboard: board } = convert({ variables: set(10), tiles: [] })
        expect(board.filters?.slice(1)).toEqual([
            {
                id: 'variable-v',
                type: 'variable',
                label: 'v',
                config: { name: 'v', source: 'textbox', default: { values: ['10'] } },
            },
        ])
    })

    it('leaves out a variable only a tile kept as a note saved', () => {
        const tile: any = sqlTile('A', 'secret@example.com')
        tile.insight.query.source.connectionId = 'c'
        const { dashboard: board } = convert({ tiles: [tile] })
        expect(board.filters?.slice(1) ?? []).toEqual([])
    })

    it('makes one filter for two SQL variables that share a code name, and says so', () => {
        const { dashboard: board, report } = convert({
            variables: { ...set('a'), other: { variableId: 'other', code_name: 'v', value: 'b' } },
            tiles: [],
        })
        expect(board.filters?.slice(1).map((filter) => filter.id)).toEqual(['variable-v'])
        expect(report.notes.join(' ')).toContain("couldn't become a filter")
    })

    it.each([
        ['a heading and body', '# Dashboards\r\n\r\nSome body', 6, '# Dashboards\n\nSome body', 5, 'Dashboards'],
        ['only a heading', '## Section', 6, '## Section', 3, 'Section'],
        ['more text than its v1 card showed', 'line\n'.repeat(40), 2, 'line\n'.repeat(40), 9, ''],
    ])('keeps a text card with %s as its text, sized to it', (_name, body, v1Rows, text, rows, title) => {
        const { dashboard: board, report } = convert({
            tiles: [{ text: { body }, layouts: { sm: { x: 0, y: 0, w: 12, h: v1Rows } } }],
        })
        const tile = (board.tabs[0] as any).tiles[0]
        expect(tile.panel.title).toBeUndefined()
        expect(tile.panel.config.text).toBe(text)
        expect(tile.place.h).toBe(rows)
        expect(report.tiles[0].title).toBe(title)
    })

    it('keeps a region map as a note, since boards only draw countries', () => {
        const query: any = trends('WorldMap')
        query.source.breakdownFilter = {
            breakdowns: [{ property: '$geoip_country_code' }, { property: '$geoip_subdivision_1_code' }],
        }
        const { report: converting } = importPostHog({ tiles: [insightTile('Regions', query)] }, [])
        expect(converting.tiles[0].status).toBe('unsupported')
    })

    it('drops fields the query schema no longer has, so the query still runs', () => {
        const groupedProperties = {
            type: 'AND',
            values: [
                {
                    type: 'OR',
                    values: [{ type: 'event', key: '$browser', operator: 'exact', value: ['Chrome'] }],
                },
            ],
        }
        const saved = {
            kind: 'InsightVizNode',
            full: null,
            source: {
                kind: 'TrendsQuery',
                series: [{ kind: 'EventsNode', event: 'signed_up', math: null, removedField: 1 }],
                trendsFilter: { display: 'ActionsLineGraph', showGridLines: false, showLegend: false },
                properties: groupedProperties,
            },
        }
        const { dashboard: converted, report: converting } = importPostHog(
            { tiles: [insightTile('Signups', saved)] },
            [],
            querySchema.definitions
        )
        const tile = converted.tabs.flatMap((tab) => ('tiles' in tab ? tab.tiles : []))[0] as any
        expect(tile.panel.config.query.query).toEqual({
            kind: 'InsightVizNode',
            full: null,
            source: {
                kind: 'TrendsQuery',
                series: [{ kind: 'EventsNode', event: 'signed_up', math: null }],
                trendsFilter: { display: 'ActionsLineGraph', showLegend: false },
                properties: groupedProperties,
            },
        })
        expect(tile.panel.config.viz).toEqual({ type: 'line', options: { showGrid: false } })
        expect(converting.tiles[0].reasons).toEqual([
            'Settings the query no longer supports were left out: source.series.removedField.',
        ])
    })
})
