import type { EmojiEntry, EmojiGroup } from './emojiDataLogic'
import { emojiGridLayout } from './emojiGridLayout'

function group(key: string, count: number): EmojiGroup {
    const emojis: EmojiEntry[] = Array.from({ length: count }, (_, index) => ({
        emoji: `${key}${index}`,
        label: `${key} ${index}`,
        shortcode: `${key}_${index}`,
        keywords: [],
    }))
    return { key, label: key, emojis }
}

describe('emojiGridLayout', () => {
    it('numbers emojis across groups and maps each back to its row', () => {
        const { rows, rowOfItem, rowOfGroup } = emojiGridLayout([group('a', 5), group('b', 3)], 4)

        expect(rows.map((row) => (row.kind === 'label' ? `label:${row.group.key}` : row.firstItemIndex))).toEqual([
            'label:a',
            0,
            4,
            'label:b',
            5,
        ])
        expect(rowOfItem).toEqual([1, 1, 1, 1, 2, 4, 4, 4])
        expect(rowOfGroup).toEqual({ a: 0, b: 3 })
    })
})
