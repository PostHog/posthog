// AUTO-GENERATED — do not edit

import hooks0 from '@/tools/dataWarehouse/viewGetHooks'
import hooks1 from '@/tools/engineeringAnalytics/redactFailureLogsHooks'
import hooks2 from '@/tools/errorTracking/platformAlertHooks'
import hooks3 from '@/tools/errorTracking/platformAlertReadHooks'
import hooks4 from '@/tools/experiments/createExperimentHooks'
import hooks5 from '@/tools/experiments/getExperimentHooks'
import hooks6 from '@/tools/experiments/launchExperimentHooks'
import hooks7 from '@/tools/experiments/listExperimentsHooks'
import hooks8 from '@/tools/experiments/updateExperimentHooks'
import hooks9 from '@/tools/featureFlags/conditionIdHooks'
import hooks10 from '@/tools/featureFlags/createFeatureFlagHooks'
import hooks11 from '@/tools/featureFlags/updateFeatureFlagHooks'
import hooks12 from '@/tools/groups/findGroupHooks'
import hooks13 from '@/tools/logs/groupByRedactionHooks'
import hooks14 from '@/tools/logs/queryLogsHooks'
import hooks15 from '@/tools/logs/redactCredentialsHooks'
import hooks16 from '@/tools/replay/sessionRecordingGetHooks'
import hooks17 from '@/tools/signals/errorTrackingIssueReportsHooks'
import hooks18 from '@/tools/signals/inboxMySettingsHooks'
import type { ToolHooks } from '@/tools/tool-hooks'
import hooks19 from '@/tools/workflows/broadcastLinkHooks'
import hooks20 from '@/tools/workflows/dataSuggestionCreateHooks'
import hooks21 from '@/tools/workflows/testSenderNoteHooks'
import hooks22 from '@/tools/workflows/workflowGetHooks'

export const GENERATED_TOOL_HOOKS: Record<string, ToolHooks<any>> = {
    'dataWarehouse/viewGetHooks': hooks0,
    'engineeringAnalytics/redactFailureLogsHooks': hooks1,
    'errorTracking/platformAlertHooks': hooks2,
    'errorTracking/platformAlertReadHooks': hooks3,
    'experiments/createExperimentHooks': hooks4,
    'experiments/getExperimentHooks': hooks5,
    'experiments/launchExperimentHooks': hooks6,
    'experiments/listExperimentsHooks': hooks7,
    'experiments/updateExperimentHooks': hooks8,
    'featureFlags/conditionIdHooks': hooks9,
    'featureFlags/createFeatureFlagHooks': hooks10,
    'featureFlags/updateFeatureFlagHooks': hooks11,
    'groups/findGroupHooks': hooks12,
    'logs/groupByRedactionHooks': hooks13,
    'logs/queryLogsHooks': hooks14,
    'logs/redactCredentialsHooks': hooks15,
    'replay/sessionRecordingGetHooks': hooks16,
    'signals/errorTrackingIssueReportsHooks': hooks17,
    'signals/inboxMySettingsHooks': hooks18,
    'workflows/broadcastLinkHooks': hooks19,
    'workflows/dataSuggestionCreateHooks': hooks20,
    'workflows/testSenderNoteHooks': hooks21,
    'workflows/workflowGetHooks': hooks22,
}
