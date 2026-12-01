import { useEffect, useState } from 'react'
import { useDebouncedCallback } from 'use-debounce'

import { AnyPropertyFilter, PropertyFilterType } from '~/types'

import { HogFlow } from '../types'

type HogFlowEdge = HogFlow['edges'][number]

const COUNTABLE_PROPERTY_TYPES: string[] = [PropertyFilterType.Person, PropertyFilterType.Cohort]

export function isCountableCondition(filters?: { properties?: unknown } | null): boolean {
    const properties = filters?.properties ?? []
    if (!Array.isArray(properties) || properties.length === 0) {
        return false
    }
    return (properties as AnyPropertyFilter[]).every(
        (property) => property.type != null && COUNTABLE_PROPERTY_TYPES.includes(property.type)
    )
}

export function getBranchRemovalDisabledReason(
    branchEdges: HogFlowEdge[],
    conditionIndex: number,
    edgesByActionId: Record<string, HogFlowEdge[]>
): string | undefined {
    const branchEdge = branchEdges.find((e) => e.index === conditionIndex)
    if (!branchEdge) {
        return undefined
    }
    const targetEdges = edgesByActionId[branchEdge.to] ?? []
    const hasOtherIncomingEdges = targetEdges.some((e) => e.to === branchEdge.to && e !== branchEdge)
    return hasOtherIncomingEdges ? undefined : 'Clean up branching steps first'
}

export function removeBranchEdge(branchEdges: HogFlowEdge[], conditionIndex: number): HogFlowEdge[] {
    return branchEdges.filter((e) => e.index !== conditionIndex).map((edge, i) => ({ ...edge, index: i }))
}

export function normalizeCohortPercentages(count: number): number[] {
    if (count <= 0) {
        return []
    }
    const hundredthsPerPercent = 100
    const totalHundredths = 100 * hundredthsPerPercent
    const base = Math.floor(totalHundredths / count)
    const leftover = totalHundredths - base * count
    return Array.from({ length: count }, (_, i) => (base + (i < leftover ? 1 : 0)) / hundredthsPerPercent)
}

const FLOAT_SUM_TOLERANCE = 1e-9

export function cohortPercentagesAddUp(percentages: number[]): boolean {
    const total = percentages.reduce((sum, percentage) => sum + percentage, 0)
    return Math.abs(total - 100) < FLOAT_SUM_TOLERANCE
}

export function parseCohortPercentage(value: string): number {
    const parsed = Number.parseFloat(value)
    if (!Number.isFinite(parsed)) {
        return 0
    }
    return Math.min(100, Math.max(0, parsed))
}

export function updateOptionalName<T>(obj: T & { name?: string }, name: string | undefined): T & { name?: string } {
    const updated = { ...obj }
    if (name) {
        updated.name = name
    } else {
        delete updated.name
    }
    return updated
}

export function updateItemWithOptionalName<T>(
    items: Array<T & { name?: string }>,
    index: number,
    name: string | undefined
): Array<T & { name?: string }> {
    return items.map((item, i) => {
        if (i !== index) {
            return item
        }
        return updateOptionalName(item, name)
    })
}

export function useNameInputs<T extends { name?: string }>(
    items: T[],
    updateItems: (items: T[]) => void
): {
    localNames: (string | undefined)[]
    handleNameChange: (index: number, value: string | undefined) => void
} {
    const [localNames, setLocalNames] = useState<(string | undefined)[]>((items ?? []).map((item) => item.name))

    useEffect(() => {
        setLocalNames((items ?? []).map((item) => item.name))
    }, [items?.length, items])

    const handleNameChange = (index: number, value: string | undefined): void => {
        const newNames = [...localNames]
        newNames[index] = value
        setLocalNames(newNames)

        updateItems(updateItemWithOptionalName(items, index, value))
    }

    return {
        localNames,
        handleNameChange,
    }
}

export function useDebouncedNameInput<T extends { name?: string }>(
    item: T,
    updateItem: (item: T) => void,
    debounceDelay: number = 300
): {
    localName: string | undefined
    handleNameChange: (value: string | undefined) => void
} {
    const [localName, setLocalName] = useState<string | undefined>(item.name)

    useEffect(() => {
        setLocalName(item.name)
    }, [item.name])

    const debouncedUpdate = useDebouncedCallback((value: string | undefined) => {
        updateItem(updateOptionalName(item, value))
    }, debounceDelay)

    const handleNameChange = (value: string | undefined): void => {
        setLocalName(value)

        debouncedUpdate(value)
    }

    return {
        localName,
        handleNameChange,
    }
}
