import { createHash } from 'node:crypto'

import type { Context } from '@/tools/types'

import type { RedisLike } from '../cache/RedisCache'

const COOLDOWN_SECONDS = 7 * 24 * 60 * 60
const MAX_DELIVERIES = 3
// Redis is not a permanent store, so every key needs a TTL to free the memory of users who stop using the MCP. The count therefore resets 180 days after the last delivery, and a user who reached the hard stop can get up to three more notices after that.
const DELIVERY_COUNT_TTL_SECONDS = 180 * 24 * 60 * 60

export interface SelfDrivingCapKeys {
    cooldown: string
    count: string
}

/** Keys of the activation notice cap for one user in one project, shared by the notice and the status note. */
export function selfDrivingCapKeys(context: Context, projectId: string, distinctId: string): SelfDrivingCapKeys {
    const identity = createHash('sha256')
        .update(JSON.stringify([context.api.config.baseUrl, projectId, distinctId]))
        .digest('base64url')
    const prefix = `mcp:guidance:sd-activation:cap:{${identity}}`
    return { cooldown: `${prefix}:cooldown`, count: `${prefix}:count` }
}

// A malformed count reads as the hard stop, so that a bad value never adds deliveries.
function isBelowHardStop(count: string | null): boolean {
    const delivered = Number(count ?? 0)
    return Number.isInteger(delivered) && delivered < MAX_DELIVERIES
}

export async function isSelfDrivingCapOpen(redis: RedisLike, keys: SelfDrivingCapKeys): Promise<boolean> {
    const [cooldown, count] = await Promise.all([redis.get(keys.cooldown), redis.get(keys.count)])
    return cooldown === null && isBelowHardStop(count)
}

/**
 * Reserves one delivery: takes the cooldown key with SET NX as a lock, then raises the count while it holds the lock, so concurrent calls deliver at most once.
 * Returns undefined when the cooldown or the hard stop applies, or when another call holds the lock.
 * Otherwise returns a release function that restores the count and frees the cooldown, for a caller that ends without delivering.
 */
export async function reserveSelfDrivingCapDelivery(
    redis: RedisLike,
    keys: SelfDrivingCapKeys
): Promise<(() => Promise<void>) | undefined> {
    if ((await redis.set(keys.cooldown, '1', 'EX', COOLDOWN_SECONDS, 'NX')) !== 'OK') {
        return undefined
    }
    let previous: { count: string | null; ttl: number } | undefined
    const release = async (): Promise<void> => {
        // Restore the count before the cooldown key is deleted, because a call that takes the freed lock reads the count.
        try {
            if (previous?.count === null) {
                await redis.del(keys.count)
            } else if (previous) {
                const ttl = previous.ttl > 0 ? previous.ttl : DELIVERY_COUNT_TTL_SECONDS
                await redis.set(keys.count, previous.count, 'EX', ttl)
            }
        } finally {
            await redis.del(keys.cooldown)
        }
    }
    try {
        const [count, ttl] = await Promise.all([redis.get(keys.count), redis.ttl(keys.count)])
        if (!isBelowHardStop(count)) {
            await release()
            return undefined
        }
        previous = { count, ttl }
        await redis.set(keys.count, String(Number(count ?? 0) + 1), 'EX', DELIVERY_COUNT_TTL_SECONDS)
        return release
    } catch (error) {
        await release().catch(() => undefined)
        throw error
    }
}
