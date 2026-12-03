import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { PINNED_PAGE_SIZE, pinnedPage, sidebarPinnedPageLogic } from './sidebarPinnedPageLogic'

const pins = Array.from({ length: 12 }, (_, index) => `pin-${index}`)

describe('sidebarPinnedPageLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    test.each([
        { name: 'shows the first page in stored order', shownCount: 5, searching: false, shown: 5, hidden: 7 },
        { name: 'shows the next page after show more', shownCount: 10, searching: false, shown: 10, hidden: 2 },
        { name: 'hides nothing past the end', shownCount: 15, searching: false, shown: 12, hidden: 0 },
        { name: 'shows every match while searching', shownCount: 5, searching: true, shown: 12, hidden: 0 },
    ])('$name', ({ shownCount, searching, shown, hidden }) => {
        const page = pinnedPage(pins, shownCount, searching)
        expect(page.shown).toEqual(pins.slice(0, shown))
        expect(page.hiddenCount).toBe(hidden)
    })

    test('show more grows only the pane it was asked for', async () => {
        const logic = sidebarPinnedPageLogic()
        logic.mount()

        await expectLogic(logic, () => {
            logic.actions.showMorePinned('release')
            logic.actions.showMorePinned('release')
        }).toFinishAllListeners()

        expect(logic.values.shownCount('release')).toBe(PINNED_PAGE_SIZE * 3)
        expect(logic.values.shownCount('analytics')).toBe(PINNED_PAGE_SIZE)
    })
})
