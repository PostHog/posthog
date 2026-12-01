import type { TeamWorkflowsConfigApi } from '~/generated/core/api.schemas'

import { UTM_TAG_KEYS, type UtmTagKey, type UtmTagValues } from './UtmTagFields'

export interface TeamUtmDefaults {
    enabled: boolean
    params: UtmTagValues
}

export function cleanUtmParams(params: UtmTagValues | null | undefined): UtmTagValues {
    const cleaned: UtmTagValues = {}
    for (const key of UTM_TAG_KEYS) {
        const value = params?.[key]?.trim()
        if (value) {
            cleaned[key] = value
        }
    }
    return cleaned
}

export function getTeamUtmDefaults(config: TeamWorkflowsConfigApi | null | undefined): TeamUtmDefaults {
    return { enabled: config?.email_utm_tags_enabled === true, params: cleanUtmParams(config?.email_utm_params) }
}

export function newEmailUtmConfig(defaults: TeamUtmDefaults): {
    utm_tags_enabled: boolean
    utm_params: UtmTagValues
    utm_params_from_default: UtmTagKey[]
} {
    return {
        utm_tags_enabled: defaults.enabled,
        utm_params: { ...defaults.params },
        utm_params_from_default: [...UTM_TAG_KEYS],
    }
}

export function utmKeysFromDefaultAfterEdit(
    fromDefault: UtmTagKey[] | undefined,
    previous: UtmTagValues,
    next: UtmTagValues
): UtmTagKey[] {
    const following = fromDefault ?? [...UTM_TAG_KEYS]
    return following.filter((key) => (previous[key] ?? '') === (next[key] ?? ''))
}

export function matchesTeamUtmDefaults(params: UtmTagValues, defaults: TeamUtmDefaults): boolean {
    const cleaned = cleanUtmParams(params)
    return UTM_TAG_KEYS.every((key) => (cleaned[key] ?? '') === (defaults.params[key] ?? ''))
}

export function utmKeysFollowingSavedDefault(current: UtmTagValues, saved: UtmTagValues): UtmTagKey[] {
    const cleanedCurrent = cleanUtmParams(current)
    const cleanedSaved = cleanUtmParams(saved)
    return UTM_TAG_KEYS.filter((key) => (cleanedCurrent[key] ?? '') === (cleanedSaved[key] ?? ''))
}
