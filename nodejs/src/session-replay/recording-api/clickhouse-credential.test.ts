import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { register } from 'prom-client'

import { overrideConfigWithEnv } from '~/common/config/config'
import { logger } from '~/common/utils/logger'
import { getDefaultSessionRecordingApiConfig } from '~/ingestion/pipelines/sessionreplay/config'

import { recordingApiClickHouseCredential } from './clickhouse-credential'

const FALLBACK_METRIC = 'recording_api_clickhouse_password_fallback_total'

describe('recordingApiClickHouseCredential', () => {
    let dir: string

    beforeEach(() => {
        dir = mkdtempSync(join(tmpdir(), 'recording-api-credential-'))
        register.getSingleMetric(FALLBACK_METRIC)?.reset()
    })

    afterEach(() => {
        rmSync(dir, { recursive: true, force: true })
        jest.restoreAllMocks()
    })

    it('reads the configured token file, and counts and labels a fallback as the recording API', async () => {
        const warn = jest.spyOn(logger, 'warn').mockImplementation(() => undefined)
        const tokenFile = join(dir, 'token')
        const credential = recordingApiClickHouseCredential(
            overrideConfigWithEnv(getDefaultSessionRecordingApiConfig(), {
                CLICKHOUSE_USER: 'recording_api',
                CLICKHOUSE_PASSWORD: 'static',
                CLICKHOUSE_PASSWORD_FILE: tokenFile,
            })
        )

        writeFileSync(tokenFile, 'the-token')
        await expect(credential.auth()).resolves.toEqual({ username: 'recording_api', password: 'the-token' })

        writeFileSync(tokenFile, '')
        await expect(credential.auth()).resolves.toEqual({ username: 'recording_api', password: 'static' })
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^\[RecordingApi\] /), expect.anything())
        const fallbacks = (await register.getSingleMetric(FALLBACK_METRIC)?.get())?.values ?? []
        expect(fallbacks.map(({ labels, value }) => [labels.reason, value])).toEqual([['empty', 1]])
    })
})
