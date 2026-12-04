import { useActions, useMountedLogic, useValues } from 'kea'

import { Badge, Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { AccessControlResourceType, ActivityTab } from '~/types'

import { dataWarehouseSetupLogic } from 'products/data_warehouse/frontend/emptyState/dataWarehouseSetupLogic'

import { new01EvidenceRefreshLogic } from './new01EvidenceRefreshLogic'
import { New01SetupAction } from './New01SetupAction'

export function New01DataChapter(): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const { setupStatus: warehouseStatus } = useValues(dataWarehouseSetupLogic)
    const { detectStatus } = useActions(dataWarehouseSetupLogic)
    useMountedLogic(new01EvidenceRefreshLogic({ chapter: 'data', refresh: detectStatus }))

    return (
        <div className="space-y-6">
            <div>
                <h2 className="text-lg">Check your incoming data</h2>
                {!currentTeam ? (
                    <p className="text-secondary" role="status">
                        Checking for events…
                    </p>
                ) : currentTeam.ingested_event ? (
                    <Badge variant="success">This project has received events.</Badge>
                ) : (
                    <p role="status" className="text-muted-foreground">
                        No events received yet. After deploying your SDK changes, use your application to send an event.
                        You can finish onboarding while you wait.
                    </p>
                )}
                <Button
                    className="mt-4"
                    variant="outline"
                    render={
                        <LinkPrimitive
                            to={urls.currentProject(urls.activity(ActivityTab.ExploreEvents))}
                            target="_blank"
                        />
                    }
                    data-attr="new-01-view-events"
                >
                    View events
                </Button>
            </div>
            <New01SetupAction
                title="Data Warehouse"
                description="Join product events with data from other tools. For example, connect billing data to compare usage across subscription plans."
                label="Connect a source"
                to={urls.dataWarehouseSourceNew()}
                dataAttr="new-01-connect-source"
                resourceType={AccessControlResourceType.ExternalDataSource}
                status={{ state: warehouseStatus, label: 'Source or table connected' }}
            />
        </div>
    )
}
