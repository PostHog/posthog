import { KeyStore, SessionKey } from '~/ingestion/pipelines/sessionreplay/shared/types'

import { MemoryCachedKeyStore } from './memory-cache'

describe('MemoryCachedKeyStore', () => {
    let mockDelegate: jest.Mocked<KeyStore>
    let cachedKeyStore: MemoryCachedKeyStore

    const mockSessionKey: SessionKey = {
        plaintextKey: Buffer.from([1, 2, 3]),
        encryptedKey: Buffer.from([4, 5, 6]),
        sessionState: 'ciphertext',
    }

    beforeEach(() => {
        mockDelegate = {
            start: jest.fn().mockResolvedValue(undefined),
            generateKey: jest.fn().mockResolvedValue(mockSessionKey),
            getKey: jest.fn().mockResolvedValue(mockSessionKey),
            deleteKey: jest
                .fn()
                .mockResolvedValue({ status: 'deleted', deletedAt: 1700000000, deletedBy: 'test@example.com' }),
            stop: jest.fn(),
        } as unknown as jest.Mocked<KeyStore>

        cachedKeyStore = new MemoryCachedKeyStore(mockDelegate)
    })

    describe('start', () => {
        it('should call delegate start', async () => {
            await cachedKeyStore.start()

            expect(mockDelegate.start).toHaveBeenCalled()
        })

        it('should propagate delegate start error', async () => {
            mockDelegate.start.mockRejectedValue(new Error('Start failed'))

            await expect(cachedKeyStore.start()).rejects.toThrow('Start failed')
        })
    })

    describe('generateKey', () => {
        it('should call delegate and cache the result', async () => {
            const result = await cachedKeyStore.generateKey('session-123', 1, 30)

            expect(mockDelegate.generateKey).toHaveBeenCalledWith('session-123', 1, 30)
            expect(result).toEqual(mockSessionKey)

            // Second call should use cache
            mockDelegate.getKey.mockClear()
            const cachedResult = await cachedKeyStore.getKey('session-123', 1)

            expect(mockDelegate.getKey).not.toHaveBeenCalled()
            expect(cachedResult).toEqual(mockSessionKey)
        })

        it('should serve a cached key on a repeat generateKey without hitting the delegate', async () => {
            // A session grouped per batch can call generateKey once per message; only the first should
            // reach the delegate (KMS/DynamoDB), the rest come from cache.
            await cachedKeyStore.generateKey('session-123', 1, 30)
            mockDelegate.generateKey.mockClear()

            const result = await cachedKeyStore.generateKey('session-123', 1, 30)

            expect(mockDelegate.generateKey).not.toHaveBeenCalled()
            expect(result).toEqual(mockSessionKey)
        })

        it('generates a key even when a cleartext answer for the session is cached', async () => {
            mockDelegate.getKey.mockResolvedValueOnce({
                plaintextKey: Buffer.alloc(0),
                encryptedKey: Buffer.alloc(0),
                sessionState: 'cleartext',
            })
            await cachedKeyStore.getKey('session-123', 1)

            const result = await cachedKeyStore.generateKey('session-123', 1, 30)

            expect(result).toEqual(mockSessionKey)
            expect(await cachedKeyStore.getKey('session-123', 1)).toEqual(mockSessionKey)
        })

        it('should propagate delegate generateKey error', async () => {
            mockDelegate.generateKey.mockRejectedValue(new Error('Generate failed'))

            await expect(cachedKeyStore.generateKey('session-123', 1, 30)).rejects.toThrow('Generate failed')
        })
    })

    describe('getKey', () => {
        it('should call delegate on cache miss', async () => {
            const result = await cachedKeyStore.getKey('session-123', 1)

            expect(mockDelegate.getKey).toHaveBeenCalledWith('session-123', 1)
            expect(result).toEqual(mockSessionKey)
        })

        it('should return cached value on cache hit', async () => {
            // First call populates cache
            await cachedKeyStore.getKey('session-123', 1)
            mockDelegate.getKey.mockClear()

            // Second call should use cache
            const result = await cachedKeyStore.getKey('session-123', 1)

            expect(mockDelegate.getKey).not.toHaveBeenCalled()
            expect(result).toEqual(mockSessionKey)
        })

        it('keeps a cleartext answer only for the short cleartext TTL, so a key written later is used', async () => {
            const cleartext: SessionKey = {
                plaintextKey: Buffer.alloc(0),
                encryptedKey: Buffer.alloc(0),
                sessionState: 'cleartext',
            }
            mockDelegate.getKey.mockResolvedValueOnce(cleartext).mockResolvedValueOnce(mockSessionKey)
            // Driven by hand for the reasons in 'should expire cached items after ttlMs' below.
            let now = performance.now()
            const nowSpy = jest.spyOn(performance, 'now').mockImplementation(() => now)

            try {
                const store = new MemoryCachedKeyStore(mockDelegate, { cleartextTtlMs: 50 })

                expect(await store.getKey('session-123', 1)).toEqual(cleartext)
                expect(await store.getKey('session-123', 1)).toEqual(cleartext)
                expect(mockDelegate.getKey).toHaveBeenCalledTimes(1)

                now += 60
                await new Promise((resolve) => setTimeout(resolve, 5))

                expect(await store.getKey('session-123', 1)).toEqual(mockSessionKey)
                expect(await store.getKey('session-123', 1)).toEqual(mockSessionKey)
                expect(mockDelegate.getKey).toHaveBeenCalledTimes(2)
            } finally {
                nowSpy.mockRestore()
            }
        })

        it('should propagate delegate getKey error', async () => {
            mockDelegate.getKey.mockRejectedValue(new Error('Get failed'))

            await expect(cachedKeyStore.getKey('session-123', 1)).rejects.toThrow('Get failed')
        })

        it('should isolate cache entries by teamId', async () => {
            const team1Key: SessionKey = {
                plaintextKey: Buffer.from([1, 1, 1]),
                encryptedKey: Buffer.from([1, 1, 1]),
                sessionState: 'ciphertext',
            }
            const team2Key: SessionKey = {
                plaintextKey: Buffer.from([2, 2, 2]),
                encryptedKey: Buffer.from([2, 2, 2]),
                sessionState: 'ciphertext',
            }

            mockDelegate.getKey.mockResolvedValueOnce(team1Key).mockResolvedValueOnce(team2Key)

            // Same sessionId, different teams
            const result1 = await cachedKeyStore.getKey('session-123', 1)
            const result2 = await cachedKeyStore.getKey('session-123', 2)

            expect(result1.plaintextKey).toEqual(Buffer.from([1, 1, 1]))
            expect(result2.plaintextKey).toEqual(Buffer.from([2, 2, 2]))
            expect(mockDelegate.getKey).toHaveBeenCalledTimes(2)

            // Verify cache isolation - should return cached values
            mockDelegate.getKey.mockClear()
            const cachedResult1 = await cachedKeyStore.getKey('session-123', 1)
            const cachedResult2 = await cachedKeyStore.getKey('session-123', 2)

            expect(cachedResult1.plaintextKey).toEqual(Buffer.from([1, 1, 1]))
            expect(cachedResult2.plaintextKey).toEqual(Buffer.from([2, 2, 2]))
            expect(mockDelegate.getKey).not.toHaveBeenCalled()
        })
    })

    describe('retained memory', () => {
        it.each([
            ['generateKey', (store: MemoryCachedKeyStore) => store.generateKey('session-123', 1, 30)],
            ['getKey', (store: MemoryCachedKeyStore) => store.getKey('session-123', 1)],
        ])(
            'should cache a %s result in buffers that do not share memory with the delegate key',
            async (_method, fetchKey) => {
                const slab = new ArrayBuffer(64 * 1024)
                const delegateKey: SessionKey = {
                    plaintextKey: Buffer.from(slab, 0, 32).fill(7),
                    encryptedKey: Buffer.from(slab, 32, 184).fill(9),
                    sessionState: 'ciphertext',
                }
                mockDelegate.generateKey.mockResolvedValue(delegateKey)
                mockDelegate.getKey.mockResolvedValue(delegateKey)

                await fetchKey(cachedKeyStore)
                const cached = await fetchKey(cachedKeyStore)

                expect(cached).toEqual(delegateKey)
                expect(cached.plaintextKey.buffer.byteLength).toBe(32)
                expect(cached.encryptedKey.buffer.byteLength).toBe(184)
            }
        )
    })

    describe('deleteKey', () => {
        it('should clear cache and call delegate', async () => {
            // First, populate the cache
            await cachedKeyStore.getKey('session-123', 1)
            mockDelegate.getKey.mockClear()

            const result = await cachedKeyStore.deleteKey('session-123', 1, 'test@example.com')

            expect(mockDelegate.deleteKey).toHaveBeenCalledWith('session-123', 1, 'test@example.com')
            expect(result).toEqual({ status: 'deleted', deletedAt: 1700000000, deletedBy: 'test@example.com' })

            // Cache should be cleared, so next getKey should call delegate
            await cachedKeyStore.getKey('session-123', 1)
            expect(mockDelegate.getKey).toHaveBeenCalledWith('session-123', 1)
        })

        it('should clear cache even if delegate returns already_deleted', async () => {
            // First, populate the cache
            await cachedKeyStore.getKey('session-123', 1)
            mockDelegate.getKey.mockClear()

            mockDelegate.deleteKey.mockResolvedValue({
                status: 'already_deleted',
                deletedAt: 1700000000,
                deletedBy: 'original@example.com',
            })

            const result = await cachedKeyStore.deleteKey('session-123', 1, 'test@example.com')

            expect(result).toEqual({
                status: 'already_deleted',
                deletedAt: 1700000000,
                deletedBy: 'original@example.com',
            })

            // Cache should still be cleared
            await cachedKeyStore.getKey('session-123', 1)
            expect(mockDelegate.getKey).toHaveBeenCalledWith('session-123', 1)
        })

        it('should propagate delegate deleteKey error', async () => {
            mockDelegate.deleteKey.mockRejectedValue(new Error('Delete failed'))

            await expect(cachedKeyStore.deleteKey('session-123', 1, 'test@example.com')).rejects.toThrow(
                'Delete failed'
            )
        })

        it('should only clear cache for the specified team', async () => {
            const team1Key: SessionKey = {
                plaintextKey: Buffer.from([1, 1, 1]),
                encryptedKey: Buffer.from([1, 1, 1]),
                sessionState: 'ciphertext',
            }
            const team2Key: SessionKey = {
                plaintextKey: Buffer.from([2, 2, 2]),
                encryptedKey: Buffer.from([2, 2, 2]),
                sessionState: 'ciphertext',
            }

            mockDelegate.getKey.mockResolvedValueOnce(team1Key).mockResolvedValueOnce(team2Key)

            // Populate cache for both teams
            await cachedKeyStore.getKey('session-123', 1)
            await cachedKeyStore.getKey('session-123', 2)
            mockDelegate.getKey.mockClear()

            // Delete only team 1's key
            await cachedKeyStore.deleteKey('session-123', 1, 'test@example.com')

            // Team 2's key should still be cached
            const result2 = await cachedKeyStore.getKey('session-123', 2)
            expect(mockDelegate.getKey).not.toHaveBeenCalled()
            expect(result2.plaintextKey).toEqual(Buffer.from([2, 2, 2]))

            // Team 1's key should require a delegate call
            mockDelegate.getKey.mockResolvedValueOnce(team1Key)
            await cachedKeyStore.getKey('session-123', 1)
            expect(mockDelegate.getKey).toHaveBeenCalledWith('session-123', 1)
        })
    })

    describe('custom options', () => {
        it('should accept custom maxSize option', () => {
            const customCachedKeyStore = new MemoryCachedKeyStore(mockDelegate, { maxSize: 100 })

            expect(customCachedKeyStore).toBeInstanceOf(MemoryCachedKeyStore)
        })

        it('should expire cached items after ttlMs', async () => {
            const ttlMs = 50
            // lru-cache reads the clock through the performance object it captured at import, so
            // Jest's fake timers cannot reach it: they replace that global object instead of
            // patching it. A spy on the method does reach it. Drive the clock by hand, because on
            // a loaded runner the wall clock can pass ttlMs between the two reads below.
            let now = performance.now()
            const nowSpy = jest.spyOn(performance, 'now').mockImplementation(() => now)

            try {
                const customCachedKeyStore = new MemoryCachedKeyStore(mockDelegate, { ttlMs })

                // First call populates cache
                await customCachedKeyStore.getKey('session-123', 1)
                mockDelegate.getKey.mockClear()

                // Baseline: still cached while the clock has not moved
                await customCachedKeyStore.getKey('session-123', 1)
                expect(mockDelegate.getKey).not.toHaveBeenCalled()

                // Move past the TTL
                now += ttlMs + 10

                // The read above made lru-cache keep its staleness reading for ttlResolution, which
                // is 1 ms by default, and only a timer clears it. Wait for a timer that expires
                // after that one, so the next staleness check reads the clock above. Elapsed time
                // is all this wait needs, so a slow runner cannot break it.
                await new Promise((resolve) => setTimeout(resolve, 5))

                // After TTL - should call delegate
                await customCachedKeyStore.getKey('session-123', 1)
                expect(mockDelegate.getKey).toHaveBeenCalledWith('session-123', 1)
            } finally {
                nowSpy.mockRestore()
            }
        })
    })

    describe('stop', () => {
        it('should call delegate stop', () => {
            cachedKeyStore.stop()

            expect(mockDelegate.stop).toHaveBeenCalled()
        })
    })
})
