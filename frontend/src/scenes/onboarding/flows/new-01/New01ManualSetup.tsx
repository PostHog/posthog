import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { apiHostOrigin } from 'lib/utils/apiHost'
import { writeToClipboard } from 'lib/utils/writeToClipboard'
import { teamLogic } from 'scenes/teamLogic'

import { getAvailableSDKs } from '../control/sdks/getAvailableSDKs'
import {
    ProductAnalyticsSDKInstructions,
    ProductAnalyticsSDKTagOverrides,
} from '../control/sdks/product-analytics/ProductAnalyticsSDKInstructions'
import { new01SetupLogic } from './new01SetupLogic'

const sdks = getAvailableSDKs(ProductAnalyticsSDKInstructions, ProductAnalyticsSDKTagOverrides, {})

import { New01Select } from './New01Select'

export function New01ManualSetup({ teamId }: { teamId: number }): JSX.Element {
    const [selectedSDK, setSelectedSDK] = useState<string | null>(null)
    const { setupStarted } = useActions(new01SetupLogic({ teamId }))
    const { currentTeam } = useValues(teamLogic)
    const [copyStatus, setCopyStatus] = useState<string>()
    const sdk = sdks.find(({ key }) => key === selectedSDK)
    return (
        <div className="space-y-4">
            <p>Choose your framework, then use this project’s token and API host in the setup guide.</p>
            <New01Select
                value={selectedSDK}
                label="Choose your framework"
                dataAttr="new-01-manual-sdk"
                options={sdks.map((sdk) => ({ value: sdk.key, label: sdk.name }))}
                onChange={(sdk) => {
                    setSelectedSDK(sdk)
                    setupStarted('manual')
                }}
            />
            <dl className="space-y-3">
                <div>
                    <dt>Project token</dt>
                    <dd className="break-all ph-no-capture">
                        <code>{currentTeam?.api_token}</code>
                    </dd>
                </div>
                <div>
                    <dt>API host</dt>
                    <dd>
                        <code>{apiHostOrigin()}</code>
                    </dd>
                </div>
            </dl>
            <div className="flex flex-wrap gap-2">
                <Button
                    variant="outline"
                    disabled={!currentTeam?.api_token}
                    onClick={async () => {
                        if (currentTeam?.api_token) {
                            const result = await writeToClipboard(currentTeam.api_token)
                            setCopyStatus(
                                result === 'copied' ? 'Project token copied' : 'Could not copy the project token'
                            )
                        }
                    }}
                >
                    Copy project token
                </Button>
                {sdk && (
                    <Button variant="primary" render={<LinkPrimitive to={sdk.docsLink} target="_blank" />}>
                        Open setup guide
                    </Button>
                )}
            </div>
            <span role="status">{copyStatus}</span>
        </div>
    )
}
