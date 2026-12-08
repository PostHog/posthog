import { SearchItem } from 'lib/components/Search/searchItems'

import { CommandKRow, CommandKSection, LocalLists } from './commandKSections'
import { ALL_TAB, CommandKTab, STARRED_PAGE_SIZE, adjacentTab, tabCounts, tabSections } from './commandKTabs'

const FLAGS = {}

const item = (id: string, href: string | undefined, category = 'results'): SearchItem => ({
    id,
    name: id,
    category,
    href,
})

const itemRow = (section: CommandKSection['key'], searchItem: SearchItem): CommandKRow => ({
    kind: 'item',
    key: `${section}/${searchItem.id}`,
    item: searchItem,
    section,
})

const section = (key: CommandKSection['key'], rows: CommandKRow[], count?: number): CommandKSection => ({
    key,
    label: key,
    rows,
    count,
    state: 'ready',
})

const INSIGHT = item('insight', '/insights/abc')
const PERSONS = item('persons', '/persons', 'people')
const SETTING = item('timezone', '/settings/project#date-and-time', 'settings')
const LOG_OUT = item('log-out', undefined, 'actions')

const EMPTY_LOCAL: LocalLists = {
    recents: [],
    starred: [],
    shortcuts: [],
    products: [],
    sidebar: [],
    settings: [],
    create: [],
    'data-management': [],
    people: [],
    health: [],
    actions: [],
}

const build = (sections: CommandKSection[], tab: CommandKTab, emptyMode = false, starredLimit = 5): CommandKSection[] =>
    tabSections({
        sections,
        tab,
        emptyMode,
        local: EMPTY_LOCAL,
        featureFlags: FLAGS,
        starredLimit,
        railEnabled: true,
    })

const itemIds = (sections: CommandKSection[]): string[] =>
    sections.flatMap((built) => built.rows.flatMap((row) => (row.kind === 'item' ? [row.item.id] : [])))

describe('commandKTabs', () => {
    const query = [
        section('filters', [{ kind: 'message', key: 'filters/hint', text: 'hint' }]),
        section(
            'group-insight',
            [itemRow('results', INSIGHT), { kind: 'scope', key: 'see-all', type: 'insight', label: 'See all' }],
            12
        ),
        section('people', [itemRow('people', PERSONS)]),
        section('settings', [itemRow('settings', SETTING)]),
        section('actions', [itemRow('actions', LOG_OUT)]),
    ]

    test.each<[CommandKTab, string[]]>([
        [ALL_TAB, ['insight', 'persons', 'timezone', 'log-out']],
        ['analytics', ['insight']],
        ['people', ['persons']],
        ['settings', ['timezone']],
        ['release', []],
    ])('the %s tab keeps only the items its rail pane owns', (tab, expected) => {
        expect(itemIds(build(query, tab))).toEqual(expected)
    })

    it('keeps query sections such as filters on every tab, and says so when a tab has no matches', () => {
        const built = build(query, 'release')
        expect(built.map((kept) => kept.key)).toEqual(['filters', 'tab-empty'])
    })

    it('keeps a group whole, See all row and count included, when the tab hides none of it', () => {
        const [, group] = build(query, 'analytics')
        expect(group).toMatchObject({ key: 'group-insight', count: 12 })
        expect(group.rows.map((row) => row.kind)).toEqual(['item', 'scope'])
    })

    it('counts each item once on All and once on its pane', () => {
        expect(tabCounts(query, FLAGS)).toEqual({ all: 4, analytics: 1, people: 1, settings: 1 })
    })

    it.each([
        [STARRED_PAGE_SIZE, 12, STARRED_PAGE_SIZE, 'Load 5 more'],
        [10, 12, 10, 'Load 2 more'],
        [15, 12, 12, null],
    ])('All shows %i of %i starred items before a Load more row', (limit, total, shown, label) => {
        const starred = Array.from({ length: total }, (_, index) =>
            itemRow('starred', item(`starred-${index}`, `/insights/${index}`, 'starred'))
        )
        const [built] = build([section('starred', starred)], ALL_TAB, true, limit)
        expect(built.rows.filter((row) => row.kind === 'item')).toHaveLength(shown)
        const last = built.rows.at(-1)
        expect(last?.kind === 'expand' ? last.label : null).toEqual(label)
    })

    it('wraps when stepping past either end of the tabs', () => {
        const tabs: CommandKTab[] = [ALL_TAB, 'analytics', 'settings']
        expect(adjacentTab(tabs, 'settings', 1)).toEqual(ALL_TAB)
        expect(adjacentTab(tabs, ALL_TAB, -1)).toEqual('settings')
    })
})
