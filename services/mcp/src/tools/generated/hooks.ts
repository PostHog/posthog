// AUTO-GENERATED — do not edit

import hooks0 from '@/tools/aiObservability/sessionGetHooks'
import hooks1 from '@/tools/aiObservability/traceGetHooks'
import hooks2 from '@/tools/aiObservability/traceNodeGetHooks'
import hooks3 from '@/tools/dataWarehouse/viewGetHooks'
import hooks4 from '@/tools/engineeringAnalytics/redactFailureLogsHooks'
import hooks5 from '@/tools/errorTracking/platformAlertHooks'
import hooks6 from '@/tools/errorTracking/platformAlertReadHooks'
import hooks7 from '@/tools/experiments/createExperimentHooks'
import hooks8 from '@/tools/experiments/getExperimentHooks'
import hooks9 from '@/tools/experiments/launchExperimentHooks'
import hooks10 from '@/tools/experiments/listExperimentsHooks'
import hooks11 from '@/tools/experiments/updateExperimentHooks'
import hooks12 from '@/tools/featureFlags/conditionIdHooks'
import hooks13 from '@/tools/featureFlags/createFeatureFlagHooks'
import hooks14 from '@/tools/featureFlags/updateFeatureFlagHooks'
import hooks15 from '@/tools/groups/findGroupHooks'
import hooks16 from '@/tools/logs/groupByRedactionHooks'
import hooks17 from '@/tools/logs/queryLogsHooks'
import hooks18 from '@/tools/logs/redactCredentialsHooks'
import hooks19 from '@/tools/replay/sessionRecordingGetHooks'
import hooks20 from '@/tools/signals/errorTrackingIssueReportsHooks'
import hooks21 from '@/tools/signals/inboxMySettingsHooks'
import type { ToolHooks } from '@/tools/tool-hooks'
import hooks22 from '@/tools/workflows/broadcastLinkHooks'
import hooks23 from '@/tools/workflows/dataSuggestionCreateHooks'
import hooks24 from '@/tools/workflows/testSenderNoteHooks'

export const GENERATED_TOOL_HOOKS: Record<string, ToolHooks<any>> = {
    'aiObservability/sessionGetHooks': hooks0,
    'aiObservability/traceGetHooks': hooks1,
    'aiObservability/traceNodeGetHooks': hooks2,
    'dataWarehouse/viewGetHooks': hooks3,
    'engineeringAnalytics/redactFailureLogsHooks': hooks4,
    'errorTracking/platformAlertHooks': hooks5,
    'errorTracking/platformAlertReadHooks': hooks6,
    'experiments/createExperimentHooks': hooks7,
    'experiments/getExperimentHooks': hooks8,
    'experiments/launchExperimentHooks': hooks9,
    'experiments/listExperimentsHooks': hooks10,
    'experiments/updateExperimentHooks': hooks11,
    'featureFlags/conditionIdHooks': hooks12,
    'featureFlags/createFeatureFlagHooks': hooks13,
    'featureFlags/updateFeatureFlagHooks': hooks14,
    'groups/findGroupHooks': hooks15,
    'logs/groupByRedactionHooks': hooks16,
    'logs/queryLogsHooks': hooks17,
    'logs/redactCredentialsHooks': hooks18,
    'replay/sessionRecordingGetHooks': hooks19,
    'signals/errorTrackingIssueReportsHooks': hooks20,
    'signals/inboxMySettingsHooks': hooks21,
    'workflows/broadcastLinkHooks': hooks22,
    'workflows/dataSuggestionCreateHooks': hooks23,
    'workflows/testSenderNoteHooks': hooks24,
}
