import { useActions, useValues } from 'kea'

import { Badge, Button, Switch } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason, userHasAccess } from 'lib/utils/accessControlUtils'
import { eventUsageLogic } from 'lib/utils/eventUsageLogic'
import {
    VERIFY_AI_EVENTS,
    useInstallationComplete,
} from 'scenes/onboarding/flows/control/sdks/hooks/useInstallationComplete'
import { teamLogic } from 'scenes/teamLogic'

import { ProductIntentContext, ProductKey } from '~/queries/schema/schema-general'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { errorTrackingConfigurationSettingUrl } from 'products/error_tracking/frontend/scenes/ErrorTrackingScene/banners/configurationSettingUrl'

import { New01IngestionStatus } from './New01IngestionStatus'
import { New01Sections } from './New01Sections'
import { New01SetupAction } from './New01SetupAction'

export function New01MonitorChapter(): JSX.Element {
    const { featureFlags } = useValues(featureFlagLogic)
    const { currentTeam, currentTeamLoading } = useValues(teamLogic)
    const { updateCurrentTeam, addProductIntent } = useActions(teamLogic)
    const { reportAutocaptureExceptionsToggled } = useActions(eventUsageLogic)
    const aiInstalled = useInstallationComplete(VERIFY_AI_EVENTS)
    const autocaptureDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Project,
        AccessControlLevel.Admin,
        currentTeam?.user_access_level
    )
    const canViewErrors = userHasAccess(AccessControlResourceType.ErrorTracking, AccessControlLevel.Viewer)
    const canViewLogs = userHasAccess(AccessControlResourceType.Logs, AccessControlLevel.Viewer)
    const canViewMetrics =
        !!featureFlags[FEATURE_FLAGS.METRICS] &&
        userHasAccess(AccessControlResourceType.Metrics, AccessControlLevel.Viewer)
    const canViewAI = userHasAccess(AccessControlResourceType.LlmAnalytics, AccessControlLevel.Viewer)

    return (
        <div className="space-y-6">
            {canViewErrors ? (
                <div>
                    <h2 className="text-lg">Error Tracking</h2>
                    <p className="text-secondary">
                        See which exceptions are affecting users and where they originate. Enable autocapture to send
                        exceptions from your JavaScript SDK.
                    </p>
                    <label className="mb-4 flex items-center gap-3">
                        <Switch
                            id="posthog-autocapture-exceptions-switch"
                            checked={!!currentTeam?.autocapture_exceptions_opt_in}
                            disabled={currentTeamLoading}
                            disabledReason={autocaptureDisabledReason}
                            onCheckedChange={(checked) => {
                                updateCurrentTeam({ autocapture_exceptions_opt_in: checked })
                                reportAutocaptureExceptionsToggled(checked)
                                if (checked) {
                                    addProductIntent({
                                        product_type: ProductKey.ERROR_TRACKING,
                                        intent_context:
                                            ProductIntentContext.ERROR_TRACKING_EXCEPTION_AUTOCAPTURE_ENABLED,
                                    })
                                }
                            }}
                        />
                        Enable exception autocapture
                    </label>
                    <New01IngestionStatus kind="errors" />
                    <New01SetupAction
                        title="Make stack traces readable"
                        description="Upload source maps for minified code so you can find the original source of an error."
                        label="Configure source maps"
                        to={errorTrackingConfigurationSettingUrl('error-tracking-symbol-sets')}
                        dataAttr="new-01-configure-source-maps"
                        resourceType={AccessControlResourceType.ErrorTracking}
                    />
                </div>
            ) : (
                <p role="status" className="text-muted-foreground">
                    Ask a project admin for access to configure error tracking.
                </p>
            )}
            <New01Sections
                sections={[
                    canViewLogs && {
                        key: 'logs',
                        header: 'Logs',
                        dataAttr: 'new-01-monitor-logs',
                        content: (
                            <>
                                <p className="mb-3 text-secondary">
                                    Search application logs to trace what happened before and after an error.
                                </p>
                                <New01IngestionStatus kind="logs" />
                                <Button
                                    variant="outline"
                                    render={
                                        <LinkPrimitive
                                            to="https://posthog.com/docs/logs/installation"
                                            target="_blank"
                                        />
                                    }
                                >
                                    Open logs setup guide
                                </Button>
                            </>
                        ),
                    },
                    canViewMetrics && {
                        key: 'metrics',
                        header: 'Metrics',
                        dataAttr: 'new-01-monitor-metrics',
                        content: (
                            <>
                                <p className="mb-3 text-secondary">
                                    Track latency, error rates, and resource use to spot changes in service health.
                                </p>
                                <New01IngestionStatus kind="metrics" />
                                <Button
                                    variant="outline"
                                    render={<LinkPrimitive to="https://posthog.com/docs/metrics" target="_blank" />}
                                >
                                    Open metrics setup guide
                                </Button>
                            </>
                        ),
                    },
                    canViewAI && {
                        key: 'ai',
                        header: 'AI observability',
                        dataAttr: 'new-01-monitor-ai',
                        content: (
                            <div className="space-y-4">
                                <p className="text-secondary">
                                    Trace model calls to find slow requests, errors, and unexpected token costs.
                                </p>
                                <Badge variant={aiInstalled ? 'success' : 'default'}>
                                    {aiInstalled ? 'AI events received' : 'Waiting for AI events'}
                                </Badge>
                                <div>
                                    <Button
                                        variant="outline"
                                        render={
                                            <LinkPrimitive
                                                to="https://posthog.com/docs/llm-analytics"
                                                target="_blank"
                                            />
                                        }
                                    >
                                        Open AI observability setup guide
                                    </Button>
                                </div>
                            </div>
                        ),
                    },
                ]}
            />
        </div>
    )
}
