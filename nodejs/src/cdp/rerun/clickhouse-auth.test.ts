import { mkdtemp, rm, writeFile } from 'fs/promises'
import { tmpdir } from 'os'
import { join } from 'path'

import { createClickHouseAuthProvider } from './clickhouse-auth'

describe('createClickHouseAuthProvider', () => {
    let dir: string
    let tokenFile: string

    beforeEach(async () => {
        dir = await mkdtemp(join(tmpdir(), 'clickhouse-auth-'))
        tokenFile = join(dir, 'token')
    })

    afterEach(async () => {
        await rm(dir, { recursive: true, force: true })
    })

    const provider = (file: string) =>
        createClickHouseAuthProvider({
            CLICKHOUSE_USER: 'cdp',
            CLICKHOUSE_PASSWORD: 'static-password',
            CLICKHOUSE_PASSWORD_FILE: file,
        })

    it('returns the static password when no token file is set', async () => {
        await expect(provider('')()).resolves.toEqual({ username: 'cdp', password: 'static-password' })
    })

    it('reads the token file again after the token rotates', async () => {
        const auth = provider(tokenFile)

        await writeFile(tokenFile, 'token-1\n')
        await expect(auth()).resolves.toEqual({ username: 'cdp', password: 'token-1' })

        await writeFile(tokenFile, 'token-2\n')
        await expect(auth()).resolves.toEqual({ username: 'cdp', password: 'token-2' })
    })

    it.each([
        ['missing', undefined],
        ['empty', ' \n'],
    ])('rejects when the token file is %s', async (_case, content) => {
        if (content !== undefined) {
            await writeFile(tokenFile, content)
        }
        await expect(provider(tokenFile)()).rejects.toThrow()
    })
})
