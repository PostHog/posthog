import type { HedgehogActorAccessoryOption, HedgehogActorColorOption } from '@posthog/hedgehog-mode'

import { hashCodeForString } from 'lib/utils/strings'

import { MinimalHedgehogConfig } from '~/types'

const COLORS: (HedgehogActorColorOption | null)[] = [null, 'green', 'red', 'blue', 'purple', 'dark', 'light', 'sepia']

const ACCESSORIES: HedgehogActorAccessoryOption[][] = [
    [],
    ['beret'],
    ['cap'],
    ['chef'],
    ['cowboy'],
    ['glasses'],
    ['graduation'],
    ['party'],
    ['sunglasses'],
    ['tophat'],
    ['parrot'],
    ['eyepatch'],
]

/**
 * Picks a robot hedgehog for a service account, which has no gravatar or hedgehog of its own.
 * The seed is the account's generated email, which holds its UUID, so the picture stays the same after a rename.
 */
// Cached, so every render passes the same object and the hedgehog renderer does not rebuild its sprites.
const configsBySeed = new Map<string, MinimalHedgehogConfig>()

export function serviceAccountHedgehogConfig(seed: string): MinimalHedgehogConfig {
    let config = configsBySeed.get(seed)
    if (!config) {
        config = buildConfig(seed)
        configsBySeed.set(seed, config)
    }
    return config
}

function buildConfig(seed: string): MinimalHedgehogConfig {
    const hash = hashCodeForString(seed)

    return {
        use_as_profile: true,
        skin: 'robohog',
        color: COLORS[hash % COLORS.length],
        accessories: ACCESSORIES[Math.floor(hash / COLORS.length) % ACCESSORIES.length],
    }
}
