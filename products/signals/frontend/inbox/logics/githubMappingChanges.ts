import { readableErrorMessage } from 'lib/api-error'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { captureInboxSettingsChanged } from '../inboxAnalytics'

export async function saveMappingChange<T>(
    setting: string,
    newValue: string | boolean | null,
    errorMessage: string,
    save: () => Promise<T>
): Promise<T | undefined> {
    try {
        const result = await save()
        captureInboxSettingsChanged({ setting, newValue, success: true, scope: 'team' })
        return result
    } catch (error) {
        lemonToast.error(readableErrorMessage(error) || errorMessage, { capturedMessage: errorMessage })
        captureInboxSettingsChanged({ setting, newValue, success: false, scope: 'team' })
    }
}

export function updateMapping<T extends { id: string }>(
    current: T[] | null,
    updated: T | null | undefined,
    id?: string
): T[] | null {
    if (updated === undefined) {
        return current
    }
    const rows = current ?? []
    if (updated === null) {
        return rows.filter((row) => row.id !== id)
    }
    return rows.some((row) => row.id === updated.id)
        ? rows.map((row) => (row.id === updated.id ? updated : row))
        : [...rows, updated]
}
