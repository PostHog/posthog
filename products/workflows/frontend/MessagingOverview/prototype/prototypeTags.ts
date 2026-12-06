// PROTOTYPE (throwaway): the overview endpoint carries no tags, so the prototype reads them from the real hog flow
// list once and saves edits with the same partial update the Workflows list uses.
import { useValues } from 'kea'
import { useCallback, useEffect, useState } from 'react'

import { lemonToast } from '@posthog/lemon-ui'

import { teamLogic } from 'scenes/teamLogic'

import { hogFlowsList, hogFlowsPartialUpdate } from 'products/workflows/frontend/generated/api'

const cache: Record<string, Record<string, string[]>> = {}
const ownerCache: Record<string, Record<string, PrototypeOwner>> = {}

export interface PrototypeOwner {
    name: string
    email: string
    /** True when the project's workflows share one creator, so the prototype names invented sample owners. */
    sample: boolean
}

// Invented people, used only when every workflow has the same creator, so the owner facet has something to show.
const SAMPLE_OWNERS = [
    { name: 'Ada Park', email: 'ada@example.com' },
    { name: 'Jonas Weber', email: 'jonas@example.com' },
    { name: 'Priya Raman', email: 'priya@example.com' },
    { name: 'Sam Ortega', email: 'sam@example.com' },
    { name: 'Lena Fischer', email: 'lena@example.com' },
]

function sampleOwner(id: string): PrototypeOwner {
    let hash = 0
    for (const char of id) {
        hash = (hash * 31 + char.charCodeAt(0)) >>> 0
    }
    return { ...SAMPLE_OWNERS[hash % SAMPLE_OWNERS.length], sample: true }
}

export interface PrototypeTags {
    tagsById: Record<string, string[]> | null
    ownersById: Record<string, PrototypeOwner>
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
                const owners: Record<string, PrototypeOwner> = {}
                for (const flow of page.results) {
                    map[flow.id] = [...((flow as { tags?: readonly string[] }).tags ?? [])]
                    const user = flow.created_by
                    if (user) {
                        const name = [user.first_name, user.last_name].filter(Boolean).join(' ') || user.email
                        owners[flow.id] = { name, email: user.email, sample: false }
                    }
                }
                const distinct = new Set(Object.values(owners).map((owner) => owner.email))
                if (distinct.size < 2) {
                    for (const flow of page.results) {
                        owners[flow.id] = sampleOwner(flow.id)
                    }
                }
                ownerCache[key] = owners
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
    return { tagsById, ownersById: ownerCache[key] ?? {}, allTags, setTags }
}
