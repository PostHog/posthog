import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { type HogFileEntry, hogFilesLogic } from './hogFilesLogic'
import { HogsResource } from './useHogsResource'

export function useHogFiles(
    project: number,
    hog: string,
    enabled = true
): HogsResource<HogFileEntry[]> & { warning?: string } {
    const logic = hogFilesLogic({ project, hog })
    const { entries, warning, error } = useValues(logic)
    const { request, retry } = useActions(logic)
    useEffect(() => {
        if (enabled) {
            request()
        }
    }, [enabled, request])
    return { value: entries, warning, error, retry }
}
