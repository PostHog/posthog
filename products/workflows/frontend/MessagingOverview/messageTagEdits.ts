/** One change a person made in the tag picker, kept as a change so it applies to whatever the server holds when it runs. */
export interface TagEdit {
    id: number
    added: string[]
    removed: string[]
    /** The saved tags when the edit was made, for a workflow that is no longer in the loaded overview. */
    base: string[]
}

/** Tags the server saved, and the last overview request that started before the save answered. */
export interface ConfirmedTags {
    tags: string[]
    afterOverviewSeq: number
}

export function diffTagEdit(before: string[], after: string[]): Pick<TagEdit, 'added' | 'removed'> {
    return {
        added: after.filter((tag) => !before.includes(tag)),
        removed: before.filter((tag) => !after.includes(tag)),
    }
}

export function applyTagEdit(tags: string[], { added, removed }: Pick<TagEdit, 'added' | 'removed'>): string[] {
    const kept = tags.filter((tag) => !removed.includes(tag))
    return [...kept, ...added.filter((tag) => !kept.includes(tag))]
}

export function foldTagEdits(tags: string[], edits: TagEdit[]): string[] {
    return edits.reduce(applyTagEdit, tags)
}

export function sameTags(left: string[], right: string[]): boolean {
    return left.length === right.length && left.every((tag, index) => tag === right[index])
}
