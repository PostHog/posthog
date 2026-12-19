import type { EmojiEntry, EmojiGroup } from './emojiDataLogic'

export const EMOJI_GRID_COLUMNS = 9

export type EmojiGridRow =
    | { kind: 'label'; key: string; group: EmojiGroup }
    | { kind: 'emojis'; key: string; group: EmojiGroup; entries: EmojiEntry[]; firstItemIndex: number }

export interface EmojiGridLayout {
    rows: EmojiGridRow[]
    /** The row of each emoji, by its index across every group. */
    rowOfItem: number[]
    /** The label row of each group, by group key. */
    rowOfGroup: Record<string, number>
}

/** Lays the groups out as a flat list of label and emoji rows, so the grid can render only the rows in view. */
export function emojiGridLayout(groups: EmojiGroup[], columns: number = EMOJI_GRID_COLUMNS): EmojiGridLayout {
    const rows: EmojiGridRow[] = []
    const rowOfItem: number[] = []
    const rowOfGroup: Record<string, number> = {}
    let itemIndex = 0
    for (const group of groups) {
        rowOfGroup[group.key] = rows.length
        rows.push({ kind: 'label', key: `label-${group.key}`, group })
        for (let start = 0; start < group.emojis.length; start += columns) {
            const entries = group.emojis.slice(start, start + columns)
            for (let column = 0; column < entries.length; column++) {
                rowOfItem.push(rows.length)
            }
            rows.push({ kind: 'emojis', key: `${group.key}-${start}`, group, entries, firstItemIndex: itemIndex })
            itemIndex += entries.length
        }
    }
    return { rows, rowOfItem, rowOfGroup }
}
