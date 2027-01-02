import { ClickHouseCredential } from '~/common/clickhouse-credential'

import { RecordingApiMetrics } from './metrics'
import { RecordingApiConfig } from './types'

export function recordingApiClickHouseCredential(
    config: Pick<RecordingApiConfig, 'CLICKHOUSE_USER' | 'CLICKHOUSE_PASSWORD' | 'CLICKHOUSE_PASSWORD_FILE'>
): ClickHouseCredential {
    return ClickHouseCredential.fromConfig(config, {
        logPrefix: '[RecordingApi]',
        onFallback: (reason) => RecordingApiMetrics.incrementClickhousePasswordFallback(reason),
    })
}
