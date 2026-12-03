import { CLICK_MENU, type ChartClickAction, resolveChartClick } from './chartClick'

const context = { panel: {} as never, controls: {} }
const click = { label: 'Chrome' }
const entry = (key: string, disabledReason: string | null = null): ChartClickAction => ({
    key,
    label: key,
    build: () => ({ key, label: key, dataAttr: key, disabledReason }),
})

describe('resolveChartClick', () => {
    it.each([
        [
            'a chosen action runs at once',
            'filter-to',
            [entry('filter-to'), entry('exclude')],
            false,
            { run: 'filter-to' },
        ],
        [
            'a modifier opens every action',
            'filter-to',
            [entry('filter-to'), entry('exclude')],
            true,
            { menu: ['filter-to', 'exclude'] },
        ],
        [
            'the menu setting lists every action',
            CLICK_MENU,
            [entry('filter-to'), entry('exclude')],
            false,
            { menu: ['filter-to', 'exclude'] },
        ],
        [
            'an action that cannot run shows its reason in the menu',
            'filter-to',
            [entry('filter-to', 'Add a filter')],
            false,
            { menu: ['filter-to'] },
        ],
    ])('%s', (_, setting, actions, showAll, expected) => {
        const resolved = resolveChartClick(setting, actions, click, context, showAll)
        const shape =
            resolved && ('run' in resolved ? { run: resolved.run.key } : { menu: resolved.menu.map((e) => e.key) })
        expect(shape).toEqual(expected)
    })

    it('does nothing when no action applies to what was clicked', () => {
        const none: ChartClickAction = { key: 'x', label: 'x', build: () => null }
        expect(resolveChartClick(CLICK_MENU, [none], click, context, false)).toBeNull()
    })
})
