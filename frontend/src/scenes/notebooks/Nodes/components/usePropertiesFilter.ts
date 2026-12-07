import { useActions, useValues } from 'kea'
import { useMemo, useState } from 'react'

import { userPreferencesLogic } from 'lib/logic/userPreferencesLogic'

import { sortProperties } from '../utils'

export type PropertiesFilterState = {
    searchTerm: string
    setSearchTerm: (searchTerm: string) => void
    showPinnedOnly: boolean
    setShowPinnedOnly: (showPinnedOnly: boolean) => void
    hideNullValues: boolean
    setHideNullValues: (hideNullValues: boolean) => void
    filteredProperties: Record<string, any>
    numProperties: number
    totalProperties: number
    emptyMessage: string
    isFiltered: boolean
}

/** Search, null and pinned filtering shared by the Lemon and quill property lists. */
export function usePropertiesFilter(
    properties: Record<string, any>,
    pinnedProperties: string[]
): PropertiesFilterState {
    const [searchTerm, setSearchTerm] = useState('')
    const [showPinnedOnly, setShowPinnedOnly] = useState(true)
    const { hideNullValues } = useValues(userPreferencesLogic)
    const { setHideNullValues } = useActions(userPreferencesLogic)

    const filteredProperties = useMemo(() => {
        let entries = Object.entries(properties)

        if (searchTerm) {
            const normalizedSearchTerm = searchTerm.toLowerCase()
            entries = entries.filter(([key, value]) => {
                return (
                    key.toLowerCase().includes(normalizedSearchTerm) ||
                    JSON.stringify(value).toLowerCase().includes(normalizedSearchTerm)
                )
            })
        }

        if (hideNullValues) {
            entries = entries.filter(([, value]) => value !== null)
        }

        if (showPinnedOnly) {
            entries = entries.filter(([key]) => pinnedProperties.includes(key))
        }

        entries = sortProperties(entries, pinnedProperties)

        return Object.fromEntries(entries)
    }, [properties, searchTerm, hideNullValues, showPinnedOnly, pinnedProperties])

    const numProperties = Object.keys(filteredProperties).length
    const totalProperties = Object.keys(properties).length
    const isFiltered = !!searchTerm || hideNullValues || showPinnedOnly
    const emptyMessage =
        showPinnedOnly && !searchTerm && !hideNullValues
            ? `No pinned properties (${totalProperties} total)`
            : isFiltered
              ? `No properties match your filters (${totalProperties} total)`
              : 'No properties'

    return {
        searchTerm,
        setSearchTerm,
        showPinnedOnly,
        setShowPinnedOnly,
        hideNullValues,
        setHideNullValues,
        filteredProperties,
        numProperties,
        totalProperties,
        emptyMessage,
        isFiltered,
    }
}
