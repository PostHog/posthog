import { dropIntoGrid, stackTiles } from '../../grid/layout/gridTiles'
import { type SizeOf, type PanelSize } from '../../panels/core/panelSpec'
import { MAX_DASHBOARD_DESCRIPTION_LENGTH } from '../document/dashboardSchema'
import { type Dashboard, type Tile, gridTabs, isSection } from '../document/dashboardTypes'
import { allTiles, findTile } from '../document/tileTree'
import { MAX_SECTION_DEPTH, isDashboardDocument } from '../document/validateDashboard'
import { applyEdit, settleDashboard, withFolds, withoutTiles } from './dashboardEdits'

const SIZES: Record<string, PanelSize> = {
    markdown: { w: 8, h: 8, minW: 3, minH: 4 },
    line: { w: 12, h: 16, minW: 4, minH: 8, stackedRows: { min: 10, max: 16 } },
}
const sizeOf: SizeOf = (panel) => SIZES[panel.type]

const text = (id: string, x: number, y: number, w: number, h: number): Tile => ({
    id,
    place: { x, y, w, h },
    panel: { type: 'markdown', config: { text: id } },
})
const section = (id: string, x: number, y: number, w: number, tiles: Tile[]): Tile => ({
    id,
    place: { x, y, w, h: 1 },
    panel: { type: 'section', title: id, tiles },
})
const dashboard = (first: Tile[], second: Tile[] = []): Dashboard =>
    settleDashboard(
        {
            version: 2,
            title: 'Test',
            tabs: [
                { id: 'first', title: 'First', tiles: first },
                { id: 'second', title: 'Second', tiles: second },
            ],
        },
        sizeOf
    )
const places = (tiles: Tile[], grid: string): string[] =>
    tiles.flatMap((tile) => [
        `${tile.id}@${grid}: ${tile.place.x},${tile.place.y},${tile.place.w},${tile.place.h}`,
        ...(isSection(tile) ? places(tile.panel.tiles, tile.id) : []),
    ])
const allPlaces = (board: Dashboard): string[] => gridTabs(board).flatMap((tab) => places(tab.tiles, tab.id))

describe('dashboardEdits', () => {
    const nested = dashboard(
        [section('outer', 0, 0, 24, [section('inner', 0, 0, 12, [text('a', 0, 0, 6, 8)])]), text('below', 0, 18, 6, 4)],
        [text('other', 0, 0, 6, 6)]
    )

    test.each([
        {
            name: 'a section shrinks to an empty one when its last tile leaves, and what was below it moves up',
            edit: { edit: 'moveTile' as const, id: 'a', grid: 'first', x: 12, y: 40 },
            expected: [
                'outer@first: 0,0,24,10',
                'inner@outer: 0,0,12,7',
                'below@first: 0,10,6,4',
                'a@first: 12,10,6,8',
                'other@second: 0,0,6,6',
            ],
        },
        {
            name: 'a section dropped into a section inside itself stays where it is',
            edit: { edit: 'moveTile' as const, id: 'outer', grid: 'inner', x: 0, y: 0 },
            expected: allPlaces(nested),
        },
        {
            name: 'a tile dropped on a tab goes to the bottom of that tab',
            edit: { edit: 'moveTile' as const, id: 'below', grid: 'second' },
            expected: [
                'outer@first: 0,0,24,14',
                'inner@outer: 0,0,12,11',
                'a@inner: 0,0,6,8',
                'other@second: 0,0,6,6',
                'below@second: 0,6,6,4',
            ],
        },
    ])('$name', ({ edit, expected }) => {
        expect(allPlaces(applyEdit(nested, edit, sizeOf))).toEqual(expected)
    })

    it('refuses a section nested deeper than a dashboard can be loaded with', () => {
        const deepest = Array.from({ length: MAX_SECTION_DEPTH - 1 }, (_, depth) => `s${depth}`).reduceRight<Tile[]>(
            (tiles, id) => [section(id, 0, 0, 24, tiles)],
            []
        )
        const board = dashboard(deepest)
        const panel = { type: 'section' as const, title: 'Deeper', tiles: [] }
        const full = applyEdit(board, { edit: 'addTile', grid: `s${MAX_SECTION_DEPTH - 2}`, panel }, sizeOf)
        const added = allTiles(full).find((tile) => !allTiles(board).some((other) => other.id === tile.id))

        expect(isDashboardDocument(full)).toBe(true)
        expect(applyEdit(full, { edit: 'addTile', grid: added!.id, panel }, sizeOf)).toBe(full)
    })

    it('leaves a tile where it is when dropped on a grid narrower than its minimum width', () => {
        const chart: Tile = { id: 'chart', place: { x: 0, y: 0, w: 6, h: 8 }, panel: { type: 'line', config: {} } }
        const board = dashboard([chart, section('narrow', 12, 0, 3, [])])
        const edit = { edit: 'moveTile' as const, id: 'chart', grid: 'narrow', x: 0, y: 0 }

        expect(allPlaces(applyEdit(board, edit, sizeOf))).toEqual(allPlaces(board))
    })

    it('keeps fields of a place it does not know when it settles the grid', () => {
        const pinned = { ...text('a', 0, 3, 6, 8), place: { x: 0, y: 3, w: 6, h: 8, pinned: true } }

        expect(gridTabs(dashboard([pinned]))[0].tiles[0].place).toEqual({ x: 0, y: 0, w: 6, h: 8, pinned: true })
    })

    it('sets the parts of a tile inside a section and leaves its siblings alone', () => {
        const parts = { header: false, footer: false }
        const board = applyEdit(nested, { edit: 'setTilesParts', ids: ['a'], parts }, sizeOf)

        expect(findTile(board, 'a')?.panel).toMatchObject({ parts })
        expect(findTile(board, 'below')?.panel).not.toHaveProperty('parts')
    })

    it('sets the color theme and drops the key when it goes back to the default', () => {
        const themed = applyEdit(dashboard([]), { edit: 'setColorTheme', themeId: 'ocean' }, sizeOf)
        const cleared = applyEdit(themed, { edit: 'setColorTheme', themeId: null }, sizeOf)

        expect(themed.colorTheme).toBe('ocean')
        expect(cleared).not.toHaveProperty('colorTheme')
    })

    it('keeps the name when renamed to blank, and cuts a long description at the limit without splitting an emoji', () => {
        const board = dashboard([])
        expect(applyEdit(board, { edit: 'setTitle', title: '  ' }, sizeOf).title).toBe('Test')

        const long = 'a'.repeat(MAX_DASHBOARD_DESCRIPTION_LENGTH - 1) + '😀😀'
        const described = applyEdit(board, { edit: 'setDescription', description: long }, sizeOf)
        expect(described.description).toBe('a'.repeat(MAX_DASHBOARD_DESCRIPTION_LENGTH - 1) + '😀')
        expect(applyEdit(described, { edit: 'setDescription', description: ' ' }, sizeOf).description).toBeUndefined()
    })

    it('merges annotation settings and drops the key once the last one is cleared', () => {
        const styled = applyEdit(dashboard([]), { edit: 'setAnnotations', annotations: { style: 'lines' } }, sizeOf)
        const scoped = applyEdit(styled, { edit: 'setAnnotations', annotations: { scope: 'project' } }, sizeOf)
        const cleared = applyEdit(scoped, { edit: 'setAnnotations', annotations: { style: null, scope: null } }, sizeOf)

        expect(scoped.annotations).toEqual({ style: 'lines', scope: 'project' })
        expect(cleared).not.toHaveProperty('annotations')
    })

    it('previews a section moved into a narrower grid with the height and children it is saved with', () => {
        const board = dashboard([
            section('wide', 0, 0, 24, [text('left', 0, 0, 12, 8), text('right', 12, 0, 12, 8)]),
            section('half', 0, 12, 12, []),
        ])
        const wide = findTile(board, 'wide')!
        const preview = dropIntoGrid([], 12, wide, 0, 0, sizeOf)
        const saved = findTile(
            applyEdit(board, { edit: 'moveTile', id: 'wide', grid: 'half', x: 0, y: 0 }, sizeOf),
            'wide'
        )

        expect(preview.find((tile) => tile.id === 'wide')).toEqual(saved)
    })

    it('stacks tiles full width in reading order, with chart heights capped and sections restacked', () => {
        const chart = (id: string, x: number, y: number, w: number, h: number): Tile => ({
            id,
            place: { x, y, w, h },
            panel: { type: 'line', config: {} },
        })
        const tiles = [
            chart('tall', 12, 0, 12, 24),
            text('note', 0, 0, 12, 6),
            chart('short', 0, 6, 12, 4),
            section('group', 0, 24, 24, [text('right', 12, 0, 12, 4), text('left', 0, 0, 12, 8)]),
        ]

        expect(places(stackTiles(tiles, 24, sizeOf), 'tab')).toEqual([
            'note@tab: 0,0,24,6',
            'tall@tab: 0,6,24,16',
            'short@tab: 0,22,24,10',
            'group@tab: 0,32,24,15',
            'left@group: 0,0,24,8',
            'right@group: 0,8,24,4',
        ])
    })

    it('closes a section for one viewer, moving the tiles below up, without changing the saved dashboard', () => {
        const board = dashboard([
            section('group', 0, 0, 24, [text('inside', 0, 0, 24, 8)]),
            text('below', 0, 12, 24, 4),
        ])
        const saved = JSON.stringify(board)

        expect(allPlaces(withFolds(board, { group: true }, sizeOf))).toEqual([
            'group@first: 0,0,24,3',
            'inside@group: 0,0,24,8',
            'below@first: 0,3,24,4',
        ])
        expect(JSON.stringify(board)).toEqual(saved)
    })

    it('hides tiles for one viewer, closing the gaps they leave, without changing the saved dashboard', () => {
        const board = dashboard([
            section('group', 0, 0, 24, [text('gone', 0, 0, 24, 8), text('kept', 0, 8, 24, 4)]),
            text('empty', 0, 14, 24, 6),
            text('below', 0, 20, 24, 4),
        ])
        const saved = JSON.stringify(board)

        expect(allPlaces(withoutTiles(board, ['gone', 'empty'], sizeOf))).toEqual([
            'group@first: 0,0,24,7',
            'kept@group: 0,0,24,4',
            'below@first: 0,7,24,4',
        ])
        expect(JSON.stringify(board)).toEqual(saved)
    })

    it.each([
        { name: 'keeps a section at the height it was resized to', h: 18, expected: 18, collapsed: false },
        { name: 'never lets a section be shorter than its tiles need', h: 4, expected: 11, collapsed: false },
        {
            name: 'keeps the height of a closed section that the person opened and resized',
            h: 18,
            expected: 18,
            collapsed: true,
        },
    ])('$name', ({ h, expected, collapsed }) => {
        const saved = section('group', 0, 0, 24, [text('inside', 0, 0, 24, 8)])
        const board = dashboard([
            { ...saved, panel: { ...saved.panel, collapsed } } as Tile,
            text('below', 0, 12, 24, 4),
        ])
        const view = (shown: Dashboard): Dashboard => withFolds(shown, { group: false }, sizeOf)
        const group = findTile(view(board), 'group')!
        const edit = {
            edit: 'placeTiles',
            grid: 'first',
            places: { group: { ...group.place, h } },
            resized: 'group',
        } as const

        const resized = applyEdit(board, edit, sizeOf, view)
        const later = applyEdit(resized, { edit: 'moveTile', id: 'below', grid: 'first', x: 0, y: 40 }, sizeOf, view)

        expect(findTile(view(later), 'group')!.place.h).toEqual(expected)
    })

    it.each([
        { name: 'an open section a row for a description below its title', mode: 'below', collapsed: false, rows: 12 },
        { name: 'a closed section a row for a description below its title', mode: 'below', collapsed: true, rows: 4 },
        { name: 'no row for a description in an icon', mode: 'icon', collapsed: true, rows: 3 },
    ] as const)('gives $name', ({ mode, collapsed, rows }) => {
        const saved = section('group', 0, 0, 24, [text('inside', 0, 0, 24, 8)])
        const panel = { ...saved.panel, collapsed, description: 'What it groups', appearance: { description: mode } }

        const board = dashboard([{ ...saved, panel } as Tile])

        expect(findTile(board, 'group')!.place.h).toEqual(rows)
    })

    it('scales the tiles in a section made narrower, nested sections included, keeping each at its minimum width', () => {
        const board = dashboard([
            section('s', 0, 0, 24, [
                text('a', 0, 0, 12, 8),
                text('b', 12, 0, 6, 8),
                text('c', 18, 0, 6, 8),
                section('n', 0, 8, 24, [text('d', 0, 0, 12, 8)]),
            ]),
        ])
        const narrowed = applyEdit(
            board,
            { edit: 'placeTiles', grid: 'first', places: { s: { x: 0, y: 0, w: 8, h: 11 } }, resized: 's' },
            sizeOf
        )
        expect(places(gridTabs(narrowed)[0].tiles, 'first').slice(1)).toEqual([
            'a@s: 0,0,4,8',
            'b@s: 4,0,3,8',
            'c@s: 5,8,3,8',
            'n@s: 0,16,8,11',
            'd@n: 0,0,4,8',
        ])
    })

    it('auto-lays out a section in equal columns in reading order, giving spare columns to the left', () => {
        const board = dashboard([
            section('s', 0, 0, 10, [
                text('b', 5, 0, 5, 4),
                text('a', 0, 0, 5, 8),
                text('c', 0, 8, 10, 6),
                text('d', 0, 14, 4, 4),
            ]),
        ])
        const arranged = applyEdit(board, { edit: 'autoLayout', grid: 's', columns: 3 }, sizeOf)
        expect(places(gridTabs(arranged)[0].tiles, 'first').slice(1)).toEqual([
            'a@s: 0,0,4,8',
            'b@s: 4,0,3,4',
            'c@s: 7,0,3,6',
            'd@s: 0,8,4,4',
        ])
    })

    it('keeps a tile at its minimum width when auto layout gives it a narrower column', () => {
        const board = dashboard([
            section('s', 0, 0, 8, [text('a', 0, 0, 3, 4), text('b', 3, 0, 3, 4), text('c', 6, 0, 2, 4)]),
        ])
        const arranged = applyEdit(board, { edit: 'autoLayout', grid: 's', columns: 3 }, sizeOf)
        expect(places(gridTabs(arranged)[0].tiles, 'first').slice(1)).toEqual([
            'a@s: 0,0,3,4',
            'b@s: 3,0,3,4',
            'c@s: 5,4,3,4',
        ])
    })

    it('shows a tile on another tab, and a config change on either tile reaches both', () => {
        const board = dashboard([text('a', 0, 0, 8, 8)])
        const shared = applyEdit(board, { edit: 'addToGrid', id: 'a', grid: 'second' }, sizeOf)
        const copy = gridTabs(shared)[1].tiles[0]
        const edited = applyEdit(shared, { edit: 'setPanelConfig', id: copy.id, config: { text: 'new' } }, sizeOf)
        expect([findTile(edited, 'a'), findTile(edited, copy.id)].map((tile) => tile?.panel)).toEqual([
            { type: 'markdown', config: { text: 'new' }, ref: 'panel1' },
            { type: 'markdown', config: { text: 'new' }, ref: 'panel1' },
        ])

        const named = applyEdit(edited, { edit: 'setPanelText', id: copy.id, title: ' T ', description: 'D' }, sizeOf)
        const untitled = applyEdit(named, { edit: 'setPanelText', id: 'a', title: '  ' }, sizeOf)
        expect(
            [named, untitled].flatMap((board) =>
                [findTile(board, 'a'), findTile(board, copy.id)].map((tile) => [
                    tile?.panel.title,
                    tile?.panel.description,
                ])
            )
        ).toEqual([
            ['T', 'D'],
            ['T', 'D'],
            [undefined, 'D'],
            [undefined, 'D'],
        ])
    })

    it('puts an independent copy under a duplicated tile, and moves what was below it down', () => {
        const board = dashboard([
            section('s', 0, 0, 24, [text('a', 0, 0, 8, 8), text('below', 0, 8, 8, 4), text('beside', 8, 8, 8, 4)]),
        ])
        const shared = applyEdit(board, { edit: 'addToGrid', id: 'a', grid: 'second' }, sizeOf)
        const duplicated = applyEdit(shared, { edit: 'duplicateTile', id: 'a' }, sizeOf)
        const copy = allTiles(duplicated).find((tile) => !allTiles(shared).some((old) => old.id === tile.id))!
        const edited = applyEdit(duplicated, { edit: 'setPanelConfig', id: copy.id, config: { text: 'new' } }, sizeOf)

        expect(places(gridTabs(edited)[0].tiles, 'first').slice(1)).toEqual([
            'a@s: 0,0,8,8',
            'below@s: 0,16,8,4',
            'beside@s: 8,0,8,4',
            `${copy.id}@s: 0,8,8,8`,
        ])
        expect([findTile(edited, 'a'), findTile(edited, copy.id)].map((tile) => tile?.panel)).toEqual([
            { type: 'markdown', config: { text: 'a' }, ref: 'panel1' },
            { type: 'markdown', config: { text: 'new' } },
        ])
    })

    it('copies a duplicated section with its tiles under new ids', () => {
        const board = dashboard([section('s', 0, 0, 24, [section('inner', 0, 0, 12, [text('a', 0, 0, 6, 8)])])])
        const duplicated = applyEdit(board, { edit: 'duplicateTile', id: 's' }, sizeOf)
        const ids = allTiles(duplicated).map((tile) => tile.id)

        expect(new Set(ids).size).toBe(6)
        expect(allPlaces(duplicated).map((place) => place.split(': ')[1])).toEqual([
            '0,0,24,14',
            '0,0,12,11',
            '0,0,6,8',
            '0,14,24,14',
            '0,0,12,11',
            '0,0,6,8',
        ])
    })

    it('leaves the named tiles out of a duplicated section', () => {
        const board = dashboard([section('s', 0, 0, 24, [text('a', 0, 0, 8, 8), text('b', 8, 0, 8, 8)])])
        const duplicated = applyEdit(board, { edit: 'duplicateTile', id: 's', without: ['a'] }, sizeOf)
        const copy = gridTabs(duplicated)[0].tiles[1]

        expect(isSection(copy) && copy.panel.tiles.map((tile) => tile.panel)).toEqual([findTile(board, 'b')?.panel])
    })

    it('keeps the last tab with tiles when only link tabs would be left', () => {
        const board: Dashboard = {
            ...dashboard([text('a', 0, 0, 8, 8)]),
            tabs: [
                { id: 'only', title: 'Only', tiles: [] },
                { id: 'docs', title: 'Docs', href: 'https://example.com' },
            ],
        }

        expect(applyEdit(board, { edit: 'removeTab', id: 'only' }, sizeOf).tabs.map((tab) => tab.id)).toEqual([
            'only',
            'docs',
        ])
        expect(applyEdit(board, { edit: 'removeTab', id: 'docs' }, sizeOf).tabs.map((tab) => tab.id)).toEqual(['only'])
    })

    it.each(['javascript:alert(1)', '//example.com/phish'])('refuses a link tab to %s', (href) => {
        const board = dashboard([text('a', 0, 0, 8, 8)])

        expect(applyEdit(board, { edit: 'addTab', title: 'Link', href }, sizeOf)).toEqual(board)
    })

    it('keeps a drag made in a folded view clear of the section in the saved layout', () => {
        const board = dashboard([
            section('group', 0, 0, 24, [text('inside', 0, 0, 24, 8)]),
            text('below', 0, 12, 12, 4),
            text('side', 12, 12, 12, 4),
        ])
        const viewed = withFolds(board, { group: true }, sizeOf)
        const grid = gridTabs(viewed)[0].tiles
        const dragged = Object.fromEntries(grid.map((tile) => [tile.id, tile.place]))
        dragged.side = { ...dragged.side, x: 0, y: 2 }
        dragged.below = { ...dragged.below, y: 6 }

        expect(allPlaces(applyEdit(board, { edit: 'placeTiles', grid: 'first', places: dragged }, sizeOf))).toEqual([
            'group@first: 0,0,24,11',
            'inside@group: 0,0,24,8',
            'below@first: 0,15,12,4',
            'side@first: 0,11,12,4',
        ])
    })

    it('drops a tile from another tab into the row the folded view showed, below the folded section', () => {
        const board = dashboard(
            [section('group', 0, 0, 24, [text('inside', 0, 0, 24, 8)]), text('below', 0, 12, 24, 4)],
            [text('other', 0, 0, 6, 6)]
        )
        const edit = { edit: 'moveTile' as const, id: 'other', grid: 'first', x: 0, y: 4 }

        expect(allPlaces(applyEdit(board, edit, sizeOf, (shown) => withFolds(shown, { group: true }, sizeOf)))).toEqual(
            ['group@first: 0,0,24,11', 'inside@group: 0,0,24,8', 'below@first: 5,11,19,4', 'other@first: 0,11,5,6']
        )
    })

    test.each<{ name: string; id: string; before: string | null; expected: string[] }>([
        {
            name: 'right, in front of a later tab',
            id: 'first',
            before: 'third',
            expected: ['second', 'first', 'third'],
        },
        { name: 'right, to the end', id: 'first', before: null, expected: ['second', 'third', 'first'] },
        { name: 'left, to the front', id: 'third', before: 'first', expected: ['third', 'first', 'second'] },
        { name: 'in front of itself', id: 'second', before: 'second', expected: ['first', 'second', 'third'] },
        {
            name: 'in front of the tab already after it',
            id: 'first',
            before: 'second',
            expected: ['first', 'second', 'third'],
        },
    ])('moves a tab $name and keeps its tiles', ({ id, before, expected }) => {
        const board = { ...nested, tabs: [...nested.tabs, { id: 'third', title: 'Third', tiles: [] }] }

        const moved = applyEdit(board, { edit: 'moveTab', id, before }, sizeOf)

        expect(moved.tabs.map((tab) => tab.id)).toEqual(expected)
        expect(allPlaces(moved).sort()).toEqual(allPlaces(board).sort())
    })
    it.each([
        { name: 'locks a value', value: ['Chrome'], expected: { locked: true, value: ['Chrome'] } },
        { name: 'unlocks', value: undefined, expected: {} },
    ])('$name on one filter and leaves the others', ({ value, expected }) => {
        const other = { id: 'b', type: 'select', config: {}, locked: true, value: ['Safari'] }
        const board = {
            ...dashboard([]),
            filters: [{ id: 'a', type: 'select', config: {}, locked: true, value: ['Edge'] }, other],
        }

        const edited = applyEdit(board, { edit: 'setFilterLocked', id: 'a', value }, sizeOf)

        expect(edited.filters).toEqual([{ id: 'a', type: 'select', config: {}, ...expected }, other])
    })
})
