import type { TraceCellLoad } from './cellLoads'
import { FirstSeen, isNew } from './firstSeen'

const READ = { firstSeen: '2026-09-02T08:30:00Z', checkedFrom: '2026-08-02' }

describe('isNew', () => {
    it.each<[string, TraceCellLoad<FirstSeen> | undefined, boolean]>([
        ['not asked for yet', undefined, false],
        ['loading', { status: 'loading' }, false],
        ['failed', { status: 'error' }, false],
        ['read and not new', { status: 'ready', value: { ...READ, isNew: false } }, false],
        ['read and new', { status: 'ready', value: { ...READ, isNew: true } }, true],
    ])('is %s: %s', (_name, load, expected) => {
        expect(isNew(load)).toBe(expected)
    })
})
