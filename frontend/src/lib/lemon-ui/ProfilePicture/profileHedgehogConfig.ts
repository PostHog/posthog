import { HedgehogConfig, MinimalHedgehogConfig } from '~/types'

import type { ProfilePictureProps } from './ProfilePicture'

// Far above the handful a real hedgehog wears, and low enough that a stored list cannot make the renderer draw
// thousands of elements.
const MAX_ACCESSORIES = 32

function isOptionalString(value: unknown): boolean {
    return value === undefined || value === null || typeof value === 'string'
}

// An accessory is a plain id, or `{ id, color }` once it has been given a colour (hedgehog-mode 0.1.0+).
function isAccessory(item: unknown): boolean {
    if (typeof item === 'string') {
        return true
    }
    if (!item || typeof item !== 'object') {
        return false
    }
    const { id, color } = item as Record<string, unknown>
    return typeof id === 'string' && isOptionalString(color)
}

export function profileHedgehogConfig(
    user: ProfilePictureProps['user']
): HedgehogConfig | MinimalHedgehogConfig | null {
    const config = user?.hedgehog_config
    if (!config?.use_as_profile) {
        return null
    }
    // A user, or a service account's key, saves this config through the API, so a malformed one must fall back
    // to another picture instead of crashing the hedgehog renderer.
    const options = ('actor_options' in config ? config.actor_options : config) as Record<string, unknown> | null
    const accessories = options?.accessories
    const valid =
        !!options &&
        typeof options === 'object' &&
        (accessories === undefined ||
            accessories === null ||
            (Array.isArray(accessories) &&
                accessories.length <= MAX_ACCESSORIES &&
                accessories.every(isAccessory))) &&
        isOptionalString(options.skin) &&
        isOptionalString(options.color)
    return valid ? (config as HedgehogConfig | MinimalHedgehogConfig) : null
}
