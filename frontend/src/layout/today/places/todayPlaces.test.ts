import { TodayPlace, placeCanDuplicate, placeHoldsItems } from './todayPlaces'

function place(overrides: Partial<TodayPlace>): TodayPlace {
    return { id: 'p1', name: 'Place', icon: 'star', items: [], showPinned: true, showRecents: true, ...overrides }
}

describe('todayPlaces', () => {
    test.each<[string, TodayPlace, boolean, boolean]>([
        ['a custom place takes items and duplicates', place({}), true, true],
        ['a built-in place keeps its own sidebar but duplicates', place({ builtin: 'analytics' }), false, true],
        ['the Chats place does neither', place({ builtin: 'chats' }), false, false],
        ['a link place does neither', place({ link: { href: '/insights', label: 'Insights' } }), false, false],
    ])('%s', (_, subject, holdsItems, canDuplicate) => {
        expect({ holdsItems: placeHoldsItems(subject), canDuplicate: placeCanDuplicate(subject) }).toEqual({
            holdsItems,
            canDuplicate,
        })
    })
})
