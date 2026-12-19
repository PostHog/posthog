import { escapePath } from '~/layout/panel-layout/ProjectTree/utils'
import { FileSystemEntry } from '~/queries/schema/schema-general'

/**
 * A release shortcut stores only its id, so it takes its name from `names`, by id. A release with no known name drops
 * out, since a row with no name says nothing. Every other record keeps its own path.
 */
export function namedReleaseEntries(entries: FileSystemEntry[], names: ReadonlyMap<string, string>): FileSystemEntry[] {
    return entries.flatMap((entry) => {
        if (entry.type !== 'release') {
            return [entry]
        }
        const name = names.get(entry.ref ?? '')
        return name ? [{ ...entry, path: escapePath(name) }] : []
    })
}

export function releasePinEntries(
    pinnedRecords: FileSystemEntry[],
    names: ReadonlyMap<string, string>
): FileSystemEntry[] {
    return namedReleaseEntries(
        pinnedRecords.filter((entry) => !!entry.ref),
        names
    )
}
