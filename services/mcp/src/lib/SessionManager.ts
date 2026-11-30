import { v7 as uuidv7 } from 'uuid'

import type { ScopedCache } from '@/lib/cache/ScopedCache'
import type { PrefixedString } from '@/lib/types'
import type { State } from '@/tools/types'

export class SessionManager {
    private cache: ScopedCache<State>

    constructor(cache: ScopedCache<State>) {
        this.cache = cache
    }

    _getKey(sessionId: string): PrefixedString<'session'> {
        return `session:${sessionId}`
    }

    async getSessionUuid(sessionId: string): Promise<string> {
        const key = this._getKey(sessionId)
        const existingSession = await this.cache.get(key)

        if (existingSession?.uuid) {
            return existingSession.uuid
        }

        // Concurrent requests for an unseen session each hold their own RequestContext, so
        // only the atomic write picks one uuid; losers adopt it instead of overwriting it.
        const newSessionUuid = uuidv7()
        if (await this.cache.setIfAbsent(key, { uuid: newSessionUuid })) {
            return newSessionUuid
        }

        return (await this.cache.get(key))?.uuid ?? newSessionUuid
    }

    async hasSession(sessionId: string): Promise<boolean> {
        const key = await this._getKey(sessionId)

        const session = await this.cache.get(key)
        return !!session?.uuid
    }

    async removeSession(sessionId: string): Promise<void> {
        const key = await this._getKey(sessionId)

        await this.cache.delete(key)
    }

    async clearAllSessions(): Promise<void> {
        await this.cache.clear()
    }
}
