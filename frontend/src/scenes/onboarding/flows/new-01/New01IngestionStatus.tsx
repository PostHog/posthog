import { useValues } from 'kea'

import { Badge } from '@posthog/quill'

import { errorTrackingSetupLogic } from 'products/error_tracking/frontend/emptyState/errorTrackingSetupLogic'
import { logsSetupLogic } from 'products/logs/frontend/emptyState/logsSetupLogic'
import { metricsSetupLogic } from 'products/metrics/frontend/emptyState/metricsSetupLogic'

const detectors = {
    errors: errorTrackingSetupLogic,
    logs: logsSetupLogic,
    metrics: metricsSetupLogic,
}

export function New01IngestionStatus({ kind }: { kind: keyof typeof detectors }): JSX.Element {
    const { setupStatus } = useValues(detectors[kind])
    const receivedLabel = { errors: 'Exceptions received', logs: 'Logs received', metrics: 'Metrics received' }[kind]

    return (
        <div className="mb-4" role="status">
            {setupStatus === 'has-data' ? (
                <Badge variant="success">{receivedLabel}</Badge>
            ) : setupStatus === 'loading' ? (
                <span className="text-secondary">Checking for data…</span>
            ) : setupStatus === 'unknown' ? (
                <span className="text-secondary">Could not verify incoming data. You can continue with setup.</span>
            ) : (
                <span className="text-secondary">
                    {setupStatus === 'waiting-for-data'
                        ? 'Capture is enabled. Waiting for the first exception.'
                        : 'No data received yet.'}
                </span>
            )}
        </div>
    )
}
