import type { TraceCellLoad } from './cellLoads'

/** When a row was first seen, read apart from its list. */
export interface FirstSeen {
    firstSeen: string | null
    /** The earliest date the read covered. Occurrences before it were never read. */
    checkedFrom: string
    isNew: boolean
}

/** New comes with the row's first seen, so a row shows no New tag until that read lands, or after it fails. */
export function isNew(load: TraceCellLoad<FirstSeen> | undefined): boolean {
    return load?.status === 'ready' && load.value.isNew
}
