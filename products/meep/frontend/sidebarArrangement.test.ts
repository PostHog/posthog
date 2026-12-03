import {
    Arrangement,
    DropTarget,
    apply,
    dropForTarget,
    mergeWithPresent,
    preserveUnavailable,
    ungroup,
} from './sidebarArrangement'

const arrangement: Arrangement = {
    loose: ['a', 'b', 'c'],
    sections: [
        { id: 'one', name: 'One', members: ['d', 'e'] },
        { id: 'two', name: 'Two', members: ['f'] },
    ],
}

function dropOn(id: string, target: DropTarget, kind: 'item' | 'section' = 'item'): Arrangement {
    const drop = dropForTarget(arrangement, kind, target)
    if (!drop) {
        throw new Error('Expected a drop target')
    }
    return apply(arrangement, id, drop)
}

describe('sidebar arrangement', () => {
    it('places a Hog above or below the target row', () => {
        expect(dropOn('c', { kind: 'item', id: 'b', fraction: 0.25 }).loose).toEqual(['a', 'c', 'b'])
        expect(dropOn('a', { kind: 'item', id: 'b', fraction: 0.75 }).loose).toEqual(['b', 'a', 'c'])
    })

    it.each([
        [false, ['a', 'd', 'e']],
        [true, ['d', 'e', 'a']],
    ])('places a Hog at the correct end of a section when folded is %s', (folded, members) => {
        const next = dropOn('a', { kind: 'section', id: 'one', fraction: 0.35, folded })
        expect(next.loose).toEqual(['b', 'c'])
        expect(next.sections[0].members).toEqual(members)
    })

    it('takes a Hog out only at the top edge of the first header', () => {
        const next = dropOn('f', { kind: 'section', id: 'one', fraction: 0.34, folded: false })
        expect(next.loose).toEqual(['a', 'b', 'c', 'f'])
        expect(next.sections[1].members).toEqual([])
        expect(dropOn('d', { kind: 'section', id: 'two', fraction: 0.1, folded: false }).sections[1].members).toEqual([
            'd',
            'f',
        ])
    })

    it('moves a section above or below another section with its members', () => {
        expect(
            dropOn('two', { kind: 'section', id: 'one', fraction: 0.25, folded: false }, 'section').sections
        ).toEqual([...arrangement.sections].reverse())
        expect(
            dropOn('one', { kind: 'section', id: 'two', fraction: 0.75, folded: false }, 'section').sections
        ).toEqual([...arrangement.sections].reverse())
    })

    it('leaves the arrangement unchanged when a drop returns a Hog or section to its current position', () => {
        expect(dropOn('b', { kind: 'item', id: 'a', fraction: 0.75 })).toBe(arrangement)
        expect(dropOn('b', { kind: 'item', id: 'b', fraction: 0.75 })).toBe(arrangement)
        expect(dropOn('two', { kind: 'section', id: 'one', fraction: 0.75, folded: false }, 'section')).toBe(
            arrangement
        )
    })

    it('ungroups a section into the end of the loose Hogs in member order', () => {
        expect(ungroup(arrangement, 'one')).toEqual({
            loose: ['a', 'b', 'c', 'd', 'e'],
            sections: [arrangement.sections[1]],
        })
    })

    it('prepends new Hogs in newest-first input order and keeps saved order and archived membership', () => {
        const present = ['newest', 'new', 'b', 'a', 'e', 'c']
        const merged = mergeWithPresent(arrangement, present)
        expect(merged.loose).toEqual(['newest', 'new', 'a', 'b', 'c'])
        expect(merged.sections.map((section) => section.members)).toEqual([['e'], []])
        expect(preserveUnavailable(merged, arrangement, present).sections.map((section) => section.members)).toEqual([
            ['e', 'd'],
            ['f'],
        ])
    })
})
