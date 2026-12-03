import { EmojiGroup } from './emojiDataLogic'
import { filterEmojiGroups, rankEmojiShortlist } from './emojiSearch'

const entry = (emoji: string, label: string, tags: string[] = []): EmojiGroup['emojis'][number] => ({
    emoji,
    label,
    shortcode: label.replace(/ /g, '_'),
    keywords: [label, ...tags],
})

const GROUPS: EmojiGroup[] = [
    {
        key: 'people-body',
        label: 'People & body',
        emojis: [entry('👍', 'thumbs up', ['+1', 'yes']), entry('🦴', 'bone', ['dog'])],
    },
    {
        key: 'animals-nature',
        label: 'Animals & nature',
        emojis: [entry('🐶', 'dog face'), entry('🐕', 'dog'), entry('🌭', 'hot dog')],
    },
]

describe('emoji search', () => {
    test.each([
        ['a shortcode prefix', 'dog', ['🐕', '🐶', '🌭', '🦴']],
        ['words across a label', 'thumb up', ['👍']],
        ['a tag', 'yes', ['👍']],
        ['nothing', 'zebra', []],
    ])('the picker and the shortlist find the same emojis for %s', (_name, query, expected) => {
        const shortlist = rankEmojiShortlist(GROUPS, query, {}).map((match) => match.entry.emoji)
        const picker = filterEmojiGroups(GROUPS, query).flatMap((group) => group.emojis.map((e) => e.emoji))
        expect(shortlist).toEqual(expected)
        expect([...picker].sort()).toEqual([...expected].sort())
    })

    it('puts the emoji the user picks more often first within a rank', () => {
        const ranked = rankEmojiShortlist(GROUPS, 'dog', { '🐶': 3 }).map((match) => match.entry.emoji)
        expect(ranked).toEqual(['🐶', '🐕', '🌭', '🦴'])
    })
})
