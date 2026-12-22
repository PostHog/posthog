import { describe, expect, test } from 'bun:test'

import { resolveCredentials } from '@/posthog/credentials'
import { KeySession } from '@/posthog/key-session'
import { fakeRuntime, TEST_CREDENTIALS } from '@/testing'

import { SymbolSetClient } from './upload'

const STORAGE = 'https://storage.example.com/'
const PUT_TARGET = { presigned_put_url: `${STORAGE}put` }
const POST_TARGET = { presigned_url: { url: `${STORAGE}post`, fields: { key: 'symbolsets/chunk' } } }
const MB = 1_000_000

// The deadline of each storage request, in seconds, in the order the files were sent.
async function storageDeadlines(
    sizes: number[],
    concurrency: number,
    target: Record<string, unknown>
): Promise<number[]> {
    const ids = sizes.map((_size, index) => `chunk-${index}`)
    const idMap = Object.fromEntries(ids.map((id) => [id, { ...target, symbol_set_id: `set-${id}` }]))
    const runtime = fakeRuntime({
        env: TEST_CREDENTIALS,
        respond: (url) => {
            if (url.endsWith('/bulk_check_upload')) {
                return { status: 200, body: { chunk_ids_to_upload: ids } }
            }
            return { status: 200, body: url.endsWith('/bulk_start_upload') ? { id_map: idMap } : {} }
        },
    })
    const deadlines: number[] = []
    const fetchApi = runtime.fetch
    runtime.fetch = async (input, init) => {
        if (!String(input).startsWith(STORAGE)) {
            return fetchApi(input, init)
        }
        deadlines.push(init!.timeoutMs! / 1000)
        return new Response(null, { status: 200 })
    }
    const credentials = await resolveCredentials(runtime, {})
    const client = new SymbolSetClient(runtime, new KeySession(runtime, credentials.key, credentials.storage))

    await client.upload(
        sizes.map((size, index) => ({
            chunkId: ids[index]!,
            releaseId: null,
            file: import.meta.path,
            size,
            contentHash: `hash-${index}`,
        })),
        { batchSize: 50, force: false, skipOnConflict: false, concurrency }
    )
    return deadlines
}

describe('the deadline of an upload to object storage', () => {
    // 30 seconds, plus the time a 50 KB/s link needs for everything it carries until the upload is done.
    test.each([
        ['one file', [MB], 10, PUT_TARGET, [50]],
        ['one file at a time', [MB, MB, MB], 1, PUT_TARGET, [50, 50, 50]],
        ['parallel files that share the link', [MB, MB, MB], 10, PUT_TARGET, [90, 90, 90]],
        ['parallel files sent as a POST', [MB, MB, MB], 10, POST_TARGET, [90, 90, 90]],
        ['more files than parallel uploads', [MB, MB, MB, MB], 2, PUT_TARGET, [70, 70, 70, 70]],
        ['a large file beside small ones', [10 * MB, MB, MB], 10, PUT_TARGET, [270, 90, 90]],
    ])('covers %s', async (_name, sizes, concurrency, target, expected) => {
        expect(await storageDeadlines(sizes, concurrency, target)).toEqual(expected)
    })
})
