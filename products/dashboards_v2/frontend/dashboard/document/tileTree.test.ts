import type { Tile } from './dashboardTypes'
import { contentTilesInOrder } from './tileTree'

const text = (id: string, y = 0): Tile => ({
    id,
    place: { x: 0, y, w: 8, h: 8 },
    panel: { type: 'markdown', title: id, config: { text: id } },
})

const section = (id: string, tiles: Tile[], colorTheme?: number, y = 0): Tile => ({
    id,
    place: { x: 0, y, w: 24, h: 10 },
    panel: { type: 'section', title: id, tiles, ...(colorTheme ? { appearance: { colorTheme } } : {}) },
})

describe('contentTilesInOrder', () => {
    it('gives each tile the theme of the nearest section that picks one, so a slideshow draws it as the grid does', () => {
        const tiles = [text('top'), section('outer', [text('a'), section('inner', [text('b')], undefined, 8)], 7, 8)]
        expect(contentTilesInOrder(tiles).map(({ id, sectionThemeId }) => [id, sectionThemeId])).toEqual([
            ['top', undefined],
            ['a', 7],
            ['b', 7],
        ])
    })
})
