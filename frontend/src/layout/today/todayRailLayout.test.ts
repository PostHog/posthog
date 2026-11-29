import { TodayRailLayout, arrangeablePanes, hiddenPanes, toggleHiddenPane } from './todayRailLayout'
import type { TodayRailPane } from './todayShellLogic'

describe('todayRailLayout', () => {
    describe('arrangeablePanes', () => {
        const railPanes: TodayRailPane[] = ['home', 'spaces', 'analytics', 'people', 'release', 'monitor', 'products']

        test.each<[string, TodayRailPane[] | null, TodayRailPane[], TodayRailPane[]]>([
            [
                'no saved order keeps the default, without the locked and pinned panes',
                null,
                railPanes,
                ['spaces', 'analytics', 'people', 'release', 'monitor'],
            ],
            [
                'a saved order wins',
                ['people', 'analytics', 'spaces', 'release', 'monitor'],
                railPanes,
                ['people', 'analytics', 'spaces', 'release', 'monitor'],
            ],
            [
                'a pane a flag turns on later lands right after the pane it follows by default',
                ['people', 'analytics', 'spaces', 'monitor'],
                railPanes,
                ['people', 'release', 'analytics', 'spaces', 'monitor'],
            ],
            [
                'a pane whose flag turns off leaves the saved order',
                ['people', 'release', 'analytics', 'spaces', 'monitor'],
                railPanes.filter((pane) => pane !== 'release'),
                ['people', 'analytics', 'spaces', 'monitor'],
            ],
        ])('%s', (_, order, panes, expected) => {
            expect(arrangeablePanes(order, panes)).toEqual(expected)
        })
    })

    describe('hiddenPanes', () => {
        const savedBeforePinned: TodayRailLayout = { order: null, hidden: [] }

        test.each<[string, TodayRailLayout, boolean]>([
            ['a layout saved before Pinned existed keeps it off the rail', savedBeforePinned, true],
            ['turning Pinned on shows it on the rail', toggleHiddenPane(savedBeforePinned, 'pinned'), false],
            [
                'turning Pinned off again hides it',
                toggleHiddenPane(toggleHiddenPane(savedBeforePinned, 'pinned'), 'pinned'),
                true,
            ],
        ])('%s', (_, layout, pinnedHidden) => {
            expect(hiddenPanes(layout).includes('pinned')).toBe(pinnedHidden)
        })
    })
})
