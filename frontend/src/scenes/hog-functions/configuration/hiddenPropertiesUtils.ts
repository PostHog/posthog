import { HogFunctionTypeType } from '~/types'

import type {
    HogFunctionAllowedHiddenPropertyApi,
    HogFunctionHiddenPropertiesApi,
} from 'products/cdp/frontend/generated/api.schemas'

// Mirrors `STRIPPED_TYPES` in `products/cdp/backend/hidden_properties.py`.
export const HIDDEN_PROPERTY_STRIPPED_TYPES: HogFunctionTypeType[] = ['destination', 'internal_destination']

export const hiddenPropertyKey = (property: HogFunctionAllowedHiddenPropertyApi): string =>
    `${property.type}:${property.group_type_index ?? ''}:${property.name}`

export const hiddenPropertyLabel = (property: HogFunctionAllowedHiddenPropertyApi): string =>
    property.type === 'event' ? property.name : `${property.name} (${property.type})`

/** Mirrors `receives_hidden_properties`: no allow list means the destination receives every property. */
export function receivesPropertiesHiddenFromYou(
    allowed: HogFunctionAllowedHiddenPropertyApi[] | null | undefined,
    hiddenFromYou: HogFunctionAllowedHiddenPropertyApi[]
): boolean {
    if (hiddenFromYou.length === 0) {
        return false
    }
    if (!allowed) {
        return true
    }
    const allowedKeys = new Set(allowed.map(hiddenPropertyKey))
    return hiddenFromYou.some((property) => allowedKeys.has(hiddenPropertyKey(property)))
}

/** Mirrors `default_allowed`: what a new destination receives when its creator doesn't choose. */
export function defaultAllowedHiddenProperties(
    hiddenProperties: HogFunctionAllowedHiddenPropertyApi[],
    hiddenFromYou: HogFunctionAllowedHiddenPropertyApi[]
): HogFunctionAllowedHiddenPropertyApi[] | null {
    if (hiddenFromYou.length === 0) {
        return null
    }
    const hiddenFromYouKeys = new Set(hiddenFromYou.map(hiddenPropertyKey))
    return hiddenProperties.filter((property) => !hiddenFromYouKeys.has(hiddenPropertyKey(property)))
}

/** The allow list a destination ends up with: a new one without a list gets the default on create. */
export function effectiveAllowedHiddenProperties(
    value: HogFunctionAllowedHiddenPropertyApi[] | null | undefined,
    isNew: boolean,
    info: HogFunctionHiddenPropertiesApi
): HogFunctionAllowedHiddenPropertyApi[] | null {
    if (value == null && isNew) {
        return defaultAllowedHiddenProperties(info.hidden_properties, info.hidden_from_you)
    }
    return value ?? null
}

/** The allow list a copy starts with: nothing hidden from you, and the default when the original receives everything. */
export function allowedHiddenPropertiesForCopy(
    value: HogFunctionAllowedHiddenPropertyApi[] | null | undefined,
    hiddenFromYou: HogFunctionAllowedHiddenPropertyApi[]
): HogFunctionAllowedHiddenPropertyApi[] | null | undefined {
    if (hiddenFromYou.length === 0) {
        return value
    }
    if (!value) {
        return undefined
    }
    const hiddenFromYouKeys = new Set(hiddenFromYou.map(hiddenPropertyKey))
    return value.filter((property) => !hiddenFromYouKeys.has(hiddenPropertyKey(property)))
}

/** Why the API would refuse this save for the current member, mirroring `HogFunctionPropertyAccessPermission`. */
export function hiddenPropertiesSaveDisabledReason(
    type: HogFunctionTypeType,
    value: HogFunctionAllowedHiddenPropertyApi[] | null | undefined,
    isNew: boolean,
    info: HogFunctionHiddenPropertiesApi | null,
    loading: boolean = false
): string | undefined {
    if (!info) {
        // If the request failed, the API still refuses what you may not save.
        return loading ? 'Loading your property access' : undefined
    }
    if (info.hidden_from_you.length === 0) {
        return undefined
    }
    if (!info.can_use_destinations || !HIDDEN_PROPERTY_STRIPPED_TYPES.includes(type)) {
        return "Some properties are hidden from you, so you can't use this"
    }
    if (receivesPropertiesHiddenFromYou(effectiveAllowedHiddenProperties(value, isNew, info), info.hidden_from_you)) {
        return 'This destination receives properties hidden from you'
    }
    return undefined
}
