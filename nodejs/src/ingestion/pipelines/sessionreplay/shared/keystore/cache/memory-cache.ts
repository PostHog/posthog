import { LRUCache } from 'lru-cache'

import { copyToOwnMemory } from '~/ingestion/pipelines/sessionreplay/shared/buffers'
import { DeleteKeyResult, KeyStore, SessionKey } from '~/ingestion/pipelines/sessionreplay/shared/types'

const MEMORY_CACHE_MAX_SIZE = 1_000_000
const MEMORY_CACHE_TTL_MS = 24 * 60 * 60 * 1000 // 24 hours
// Bounds a keyless session to one keystore read a minute, and picks up a key that appears later within a minute.
// A recorder batch that holds the cleartext answer when the key appears drops that session's later messages until it flushes.
const CLEARTEXT_CACHE_TTL_MS = 60 * 1000

export class MemoryCachedKeyStore implements KeyStore {
    private readonly cache: LRUCache<string, SessionKey>
    private readonly cleartextTtlMs: number

    constructor(
        private readonly delegate: KeyStore,
        options?: { maxSize?: number; ttlMs?: number; cleartextTtlMs?: number }
    ) {
        this.cleartextTtlMs = options?.cleartextTtlMs ?? CLEARTEXT_CACHE_TTL_MS
        this.cache = new LRUCache({
            max: options?.maxSize ?? MEMORY_CACHE_MAX_SIZE,
            ttl: options?.ttlMs ?? MEMORY_CACHE_TTL_MS,
        })
    }

    private cacheKey(sessionId: string, teamId: number): string {
        return `${teamId}:${sessionId}`
    }

    async start(): Promise<void> {
        await this.delegate.start()
    }

    async generateKey(sessionId: string, teamId: number, retentionDays: number): Promise<SessionKey> {
        // Serve a cached key if one exists, so repeated new-session sightings within a batch (grouped
        // per session) don't each hit KMS/DynamoDB — the delegate's generateKey is idempotent, so a
        // cached key is the same key it would return anyway.
        // A cached cleartext answer only says no key existed at that read, so it must not stand in for a new key.
        const cached = this.cache.get(this.cacheKey(sessionId, teamId))
        if (cached && cached.sessionState !== 'cleartext') {
            return cached
        }

        const key = await this.delegate.generateKey(sessionId, teamId, retentionDays)
        return this.store(sessionId, teamId, key)
    }

    async getKey(sessionId: string, teamId: number): Promise<SessionKey> {
        const cached = this.cache.get(this.cacheKey(sessionId, teamId))
        if (cached) {
            return cached
        }

        const key = await this.delegate.getKey(sessionId, teamId)
        return this.store(sessionId, teamId, key)
    }

    private store(sessionId: string, teamId: number, key: SessionKey): SessionKey {
        // From DynamoDB a cleartext answer means no key was found. Holding it for the full TTL would keep the
        // session unencrypted for a day after its key becomes readable, so it expires much sooner.
        if (key.sessionState === 'cleartext') {
            this.cache.set(this.cacheKey(sessionId, teamId), key, { ttl: this.cleartextTtlMs })
            return key
        }
        const retained: SessionKey = {
            ...key,
            plaintextKey: copyToOwnMemory(key.plaintextKey),
            encryptedKey: copyToOwnMemory(key.encryptedKey),
        }
        this.cache.set(this.cacheKey(sessionId, teamId), retained)
        return retained
    }

    async deleteKey(sessionId: string, teamId: number, deletedBy: string): Promise<DeleteKeyResult> {
        // Clear cache first to ensure stale data isn't served
        this.cache.delete(this.cacheKey(sessionId, teamId))
        return this.delegate.deleteKey(sessionId, teamId, deletedBy)
    }

    stop(): void {
        this.delegate.stop()
    }
}
