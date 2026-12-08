// AUTO-GENERATED — do not edit

import hooks0 from '@/tools/dataModeling/platformAlertHooks'
import hooks1 from '@/tools/dataModeling/platformAlertReadHooks'
import hooks2 from '@/tools/dataWarehouse/viewGetHooks'
import hooks3 from '@/tools/engineeringAnalytics/redactFailureLogsHooks'
import hooks4 from '@/tools/errorTracking/platformAlertHooks'
import hooks5 from '@/tools/errorTracking/platformAlertReadHooks'
import hooks6 from '@/tools/experiments/createExperimentHooks'
import hooks7 from '@/tools/experiments/getExperimentHooks'
import hooks8 from '@/tools/experiments/launchExperimentHooks'
import hooks9 from '@/tools/experiments/listExperimentsHooks'
import hooks10 from '@/tools/experiments/updateExperimentHooks'
import hooks11 from '@/tools/featureFlags/conditionIdHooks'
import hooks12 from '@/tools/featureFlags/createFeatureFlagHooks'
import hooks13 from '@/tools/featureFlags/updateFeatureFlagHooks'
import hooks14 from '@/tools/groups/findGroupHooks'
import hooks15 from '@/tools/logs/groupByRedactionHooks'
import hooks16 from '@/tools/logs/queryLogsHooks'
import hooks17 from '@/tools/logs/redactCredentialsHooks'
import hooks18 from '@/tools/replay/sessionRecordingGetHooks'
import hooks19 from '@/tools/signals/errorTrackingIssueReportsHooks'
import hooks20 from '@/tools/signals/inboxMySettingsHooks'
import type { ToolHooks } from '@/tools/tool-hooks'
import hooks21 from '@/tools/workflows/broadcastLinkHooks'
import hooks22 from '@/tools/workflows/dataSuggestionCreateHooks'
import hooks23 from '@/tools/workflows/testSenderNoteHooks'

export const GENERATED_TOOL_HOOKS: Record<string, ToolHooks<any>> = {
    'dataModeling/platformAlertHooks': hooks0,
    'dataModeling/platformAlertReadHooks': hooks1,
    'dataWarehouse/viewGetHooks': hooks2,
    'engineeringAnalytics/redactFailureLogsHooks': hooks3,
    'errorTracking/platformAlertHooks': hooks4,
    'errorTracking/platformAlertReadHooks': hooks5,
    'experiments/createExperimentHooks': hooks6,
    'experiments/getExperimentHooks': hooks7,
    'experiments/launchExperimentHooks': hooks8,
    'experiments/listExperimentsHooks': hooks9,
    'experiments/updateExperimentHooks': hooks10,
    'featureFlags/conditionIdHooks': hooks11,
    'featureFlags/createFeatureFlagHooks': hooks12,
    'featureFlags/updateFeatureFlagHooks': hooks13,
    'groups/findGroupHooks': hooks14,
    'logs/groupByRedactionHooks': hooks15,
    'logs/queryLogsHooks': hooks16,
    'logs/redactCredentialsHooks': hooks17,
    'replay/sessionRecordingGetHooks': hooks18,
    'signals/errorTrackingIssueReportsHooks': hooks19,
    'signals/inboxMySettingsHooks': hooks20,
    'workflows/broadcastLinkHooks': hooks21,
    'workflows/dataSuggestionCreateHooks': hooks22,
    'workflows/testSenderNoteHooks': hooks23,
}
