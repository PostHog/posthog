import { describe, expect, test } from 'bun:test'

import { HogError } from '@/core/errors'
import { fakeRuntime } from '@/testing'

import { withFileLock } from './file-lock'

describe('withFileLock', () => {
    test('a process that holds the lock past the stale limit keeps it while it works', async () => {
        const runtime = fakeRuntime()
        const finished: string[] = []

        const first = withFileLock(runtime, 'test.lock', async () => {
            await runtime.sleep(300_000)
            finished.push('first')
        })
        await runtime.sleep(1_000)
        const second = withFileLock(runtime, 'test.lock', async () => {
            finished.push('second')
        })
        await Promise.all([first, second])

        expect(finished).toEqual(['first', 'second'])
        expect(runtime.files['/home/test/.config/hog/test.lock']).toBeUndefined()
    })

    test("a lock file hog cannot write fails with lock_unwritable, naming hog's folder", async () => {
        const runtime = fakeRuntime()
        runtime.createFile = async (path) => {
            throw Object.assign(new Error(`EROFS: read-only file system, open '${path}'`), { code: 'EROFS' })
        }
        let worked = false

        const error = await withFileLock(runtime, 'test.lock', async () => {
            worked = true
        }).catch((caught: unknown) => caught)

        expect(error).toBeInstanceOf(HogError)
        expect(error).toMatchObject({
            code: 'lock_unwritable',
            message: expect.stringContaining('EROFS: read-only file system'),
            hint: expect.stringContaining('/home/test/.config/hog'),
            details: { errno: 'EROFS' },
        })
        expect(worked).toBe(false)
    })
})
