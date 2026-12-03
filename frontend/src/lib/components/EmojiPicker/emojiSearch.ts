import { EmojiEntry, EmojiGroup } from './emojiDataLogic'

export interface EmojiShortlistMatch {
    entry: EmojiEntry
    /** Where the query sits in the shortcode, for highlighting. -1 when it matched a tag instead. */
    matchStart: number
    matchLength: number
}

interface EmojiQuery {
    /** The query as a shortcode, such as `thumbs_up` for "thumbs up" */
    needle: string
    words: string[]
}

function parseEmojiQuery(query: string): EmojiQuery | null {
    const words = query
        .toLowerCase()
        .replace(/^:|:$/g, '')
        .split(/[\s_-]+/)
        .filter(Boolean)
    return words.length ? { needle: words.join('_'), words } : null
}

/**
 * How well an emoji matches, lower is better, or null for no match. A shortcode that starts with the query
 * ranks first, then one with a word that starts with it, then one that contains it. Last come emojis whose
 * label or tags start a word with every word of the query, so "thumb up" finds 👍.
 */
function matchEmoji(
    entry: EmojiEntry,
    { needle, words }: EmojiQuery
):
    | (Omit<EmojiShortlistMatch, 'entry'> & {
          rank: number
      })
    | null {
    const index = entry.shortcode.indexOf(needle)
    if (index >= 0) {
        const rank = index === 0 ? 0 : entry.shortcode[index - 1] === '_' ? 1 : 2
        return { rank, matchStart: index, matchLength: needle.length }
    }
    const matchesWords = words.every((word) =>
        entry.keywords.some((keyword) => keyword.startsWith(word) || keyword.includes(` ${word}`))
    )
    return matchesWords ? { rank: 3, matchStart: -1, matchLength: 0 } : null
}

export function filterEmojiGroups(groups: EmojiGroup[], search: string): EmojiGroup[] {
    const query = parseEmojiQuery(search)
    if (!query) {
        return groups
    }
    return groups
        .map((group) => ({ ...group, emojis: group.emojis.filter((entry) => matchEmoji(entry, query)) }))
        .filter((group) => group.emojis.length > 0)
}

/**
 * The best few emojis for a `:query`, Slack style: by match rank, then the emojis the user picks most, then
 * the shorter shortcode. Uses the same matching as the picker's search.
 */
export function rankEmojiShortlist(
    groups: EmojiGroup[],
    query: string,
    usageCounts: Record<string, number>,
    limit = 8
): EmojiShortlistMatch[] {
    const parsed = parseEmojiQuery(query)
    if (!parsed) {
        return []
    }
    const scored: (EmojiShortlistMatch & { rank: number })[] = []
    for (const group of groups) {
        for (const entry of group.emojis) {
            const match = matchEmoji(entry, parsed)
            if (match) {
                scored.push({ entry, ...match })
            }
        }
    }
    return scored
        .sort(
            (a, b) =>
                a.rank - b.rank ||
                (usageCounts[b.entry.emoji] ?? 0) - (usageCounts[a.entry.emoji] ?? 0) ||
                a.entry.shortcode.length - b.entry.shortcode.length
        )
        .slice(0, limit)
        .map(({ rank: _rank, ...match }) => match)
}
