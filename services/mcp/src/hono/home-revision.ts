import { createHash } from 'node:crypto'

import { isReadOnlyDefinition } from '@/tools/exec'
import { getToolCategory } from '@/tools/toolDefinitions'
import type { Context } from '@/tools/types'

import type { RedisLike } from './cache/RedisCache'
import { redisOperationsTotal } from './metrics'

const REVISION_TTL_SECONDS = 24 * 60 * 60
const INSIGHT_WRITE_TOOLS: ReadonlySet<string> = new Set(['insight-create', 'insight-update', 'insight-delete'])

type RevisionStore = Pick<RedisLike, 'get' | 'set'>

// The page shows a dashboard and saved insights, so only writes to those change what it shows.
export function changesHomePage(toolName: string): boolean {
    return (
        !isReadOnlyDefinition(toolName) &&
        (getToolCategory(toolName) === 'Dashboards' || INSIGHT_WRITE_TOOLS.has(toolName))
    )
}

// The page polls the revision and reloads its dashboard and charts when it changes. The key is per user and project,
// not per token, so a write through Claude Code reaches a page open on claude.ai.
export class HomeRevisions {
    constructor(private readonly redis: RevisionStore) {}

    async bump(context: Context): Promise<void> {
        try {
            const key = await this.key(context, await context.stateManager.getProjectId())
            // The page only compares revisions, so a timestamp works as one, and SET writes it with its expiry at once.
            await this.redis.set(key, String(Date.now()), 'EX', REVISION_TTL_SECONDS)
            redisOperationsTotal.inc({ operation: 'set', status: 'success' })
        } catch (error) {
            redisOperationsTotal.inc({ operation: 'set', status: 'error' })
            console.warn('[HomeRevisions] Failed to record a data change:', error)
        }
    }

    async read(context: Pick<Context, 'api' | 'getDistinctId'>, projectId: number): Promise<number | null> {
        try {
            const value = await this.redis.get(await this.key(context, projectId))
            redisOperationsTotal.inc({ operation: 'get', status: 'success' })
            return value === null ? 0 : Number(value) || 0
        } catch (error) {
            redisOperationsTotal.inc({ operation: 'get', status: 'error' })
            console.warn('[HomeRevisions] Failed to read the revision:', error)
            return null
        }
    }

    private async key(context: Pick<Context, 'api' | 'getDistinctId'>, projectId: number | string): Promise<string> {
        const identity = createHash('sha256')
            .update(JSON.stringify([context.api.config.baseUrl, String(projectId), await context.getDistinctId()]))
            .digest('base64url')
        return `mcp:home-revision:${identity}`
    }
}
