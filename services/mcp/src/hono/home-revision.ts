import type { Context } from '@/tools/types'

import type { RedisLike } from './cache/RedisCache'

const REVISION_TTL_SECONDS = 24 * 60 * 60

type RevisionStore = Pick<RedisLike, 'get' | 'incr' | 'expire'>

// The home page reads this count with its events poll and reloads its other sections when it moves. The key is per
// user and project, not per token, so a change made through one connection reaches a page opened through another.
export class HomeRevisions {
    constructor(private readonly redis: RevisionStore) {}

    private key(distinctId: string, projectId: number | string): string {
        return `mcp:home-revision:${encodeURIComponent(distinctId)}:${projectId}`
    }

    async bump(context: Context): Promise<void> {
        const [distinctId, projectId] = await Promise.all([
            context.getDistinctId(),
            context.stateManager.getProjectId(),
        ])
        const key = this.key(distinctId, projectId)
        await this.redis.incr(key)
        await this.redis.expire(key, REVISION_TTL_SECONDS)
    }

    async read(context: Pick<Context, 'getDistinctId'>, projectId: number): Promise<number> {
        const value = await this.redis.get(this.key(await context.getDistinctId(), projectId))
        return value === null ? 0 : Number(value) || 0
    }
}
