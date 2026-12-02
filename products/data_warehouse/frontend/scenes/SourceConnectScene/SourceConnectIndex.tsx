import { useActions, useValues } from 'kea'

import { LemonSkeleton } from '@posthog/lemon-ui'

import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { urls } from 'scenes/urls'

import { SourceConnectIndexActions } from './SourceConnectIndexActions'
import { sourceConnectIndexLogic } from './sourceConnectIndexLogic'
import { SourceConnectIndexRow } from './SourceConnectIndexRow'

export function SourceConnectIndex(): JSX.Element {
    const { loading, detectedSourcesFailed, rows } = useValues(sourceConnectIndexLogic)
    const { loadDetectedSources } = useActions(sourceConnectIndexLogic)
    const allConnected = rows.length > 0 && rows.every((row) => row.connected)

    return (
        <>
            <div>
                <h1 className="text-xl font-semibold mb-1">Import data from your tools</h1>
                <p className="text-secondary text-sm m-0">
                    <span>
                        Connect the tools your app's code uses to analyze their data next to your events in PostHog.
                    </span>
                    {rows.length > 1 && (
                        <span> You connect each one on its own page, then come back here for the next.</span>
                    )}
                </p>
            </div>
            {loading ? (
                <div className="flex flex-col gap-2">
                    <LemonSkeleton className="h-16" repeat={3} />
                </div>
            ) : detectedSourcesFailed ? (
                <LemonBanner type="error" action={{ children: 'Try again', onClick: loadDetectedSources }}>
                    Couldn't load the sources found in your code. Try again, or browse all sources instead.
                </LemonBanner>
            ) : rows.length === 0 ? (
                <LemonBanner type="info" action={{ children: 'Browse all sources', to: urls.dataWarehouseSourceNew() }}>
                    No sources found in your code yet. When Wizard or hog setup scans your app, the tools it uses show
                    up here. You can also pick a source from the full list.
                </LemonBanner>
            ) : (
                <>
                    <div className="flex flex-col gap-2">
                        {rows.map((row) => (
                            <SourceConnectIndexRow key={row.sourceType} row={row} />
                        ))}
                    </div>
                    {allConnected ? (
                        <LemonBanner type="success" action={{ children: 'Go to your sources', to: urls.sources() }}>
                            Every source found in your code is connected.
                        </LemonBanner>
                    ) : (
                        <SourceConnectIndexActions />
                    )}
                </>
            )}
        </>
    )
}
