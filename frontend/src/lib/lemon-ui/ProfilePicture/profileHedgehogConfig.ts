import { HedgehogConfig, MinimalHedgehogConfig } from '~/types'

import type { ProfilePictureProps } from './ProfilePicture'

export function profileHedgehogConfig(
    user: ProfilePictureProps['user']
): HedgehogConfig | MinimalHedgehogConfig | null {
    const config = user?.hedgehog_config
    // The generated API types leave hedgehog_config loosely typed, but the server always sends this shape.
    return config?.use_as_profile ? (config as HedgehogConfig | MinimalHedgehogConfig) : null
}
