// PROTOTYPE (throwaway): the overview endpoint carries no tags, so the prototype reads them from the real hog flow
// list once and saves edits with the same partial update the Workflows list uses.
import { useValues } from 'kea'
import { useCallback, useEffect, useState } from 'react'

import { lemonToast } from '@posthog/lemon-ui'

import { teamLogic } from 'scenes/teamLogic'

import { hogFlowsList, hogFlowsPartialUpdate } from 'products/workflows/frontend/generated/api'

const cache: Record<string, Record<string, string[]>> = {}

export interface PrototypeTags {
    tagsById: Record<string, string[]> | null
    allTags: string[]
    setTags: (workflowId: string, tags: string[]) => void
}

export function usePrototypeTags(): PrototypeTags {
    const { currentTeamId } = useValues(teamLogic)
    const key = String(currentTeamId ?? '')
    const [tagsById, setTagsById] = useState<Record<string, string[]> | null>(cache[key] ?? null)

    useEffect(() => {
        if (!currentTeamId || cache[key]) {
            return
        }
        let cancelled = false
        hogFlowsList(key, { limit: 1000 })
            .then((page) => {
                const map: Record<string, string[]> = {}
                for (const flow of page.results) {
                    map[flow.id] = [...((flow as { tags?: readonly string[] }).tags ?? [])]
                }
                cache[key] = map
                if (!cancelled) {
                    setTagsById(map)
                }
            })
            .catch(() => !cancelled && setTagsById({}))
        return () => {
            cancelled = true
        }
    }, [currentTeamId, key])

    const setTags = useCallback(
        (workflowId: string, tags: string[]) => {
            const previous = cache[key]?.[workflowId] ?? []
            const apply = (value: string[]): void => {
                cache[key] = { ...cache[key], [workflowId]: value }
                setTagsById(cache[key])
            }
            apply(tags)
            hogFlowsPartialUpdate(key, workflowId, { tags }).catch(() => {
                apply(previous)
                lemonToast.error("Couldn't save the tags. Try again.")
            })
        },
        [key]
    )

    const allTags = [...new Set(Object.values(tagsById ?? {}).flat())].sort()
    return { tagsById, allTags, setTags }
}
