import { readFile } from 'fs/promises'

import { CdpConfig } from '../config'

export type ClickHouseAuth = { username: string; password: string }
export type ClickHouseAuthProvider = () => Promise<ClickHouseAuth>

type ClickHouseAuthConfig = Pick<CdpConfig, 'CLICKHOUSE_USER' | 'CLICKHOUSE_PASSWORD' | 'CLICKHOUSE_PASSWORD_FILE'>

// The kubelet rotates the token in CLICKHOUSE_PASSWORD_FILE, so each call reads the file.
export function createClickHouseAuthProvider(config: ClickHouseAuthConfig): ClickHouseAuthProvider {
    const username = config.CLICKHOUSE_USER
    const tokenFile = config.CLICKHOUSE_PASSWORD_FILE
    if (!tokenFile) {
        const password = config.CLICKHOUSE_PASSWORD ?? ''
        return () => Promise.resolve({ username, password })
    }
    return async () => {
        const token = (await readFile(tokenFile, 'utf8')).trim()
        if (!token) {
            throw new Error(`ClickHouse token file ${tokenFile} is empty`)
        }
        return { username, password: token }
    }
}
