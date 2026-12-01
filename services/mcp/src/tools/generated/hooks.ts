// AUTO-GENERATED — do not edit

import hooks0 from '@/tools/dataWarehouse/viewGetHooks'
import hooks1 from '@/tools/engineeringAnalytics/redactFailureLogsHooks'
import hooks2 from '@/tools/errorTracking/releaseMetadataHooks'
import hooks3 from '@/tools/experiments/createExperimentHooks'
import hooks4 from '@/tools/experiments/getExperimentHooks'
import hooks5 from '@/tools/experiments/launchExperimentHooks'
import hooks6 from '@/tools/experiments/listExperimentsHooks'
import hooks7 from '@/tools/experiments/updateExperimentHooks'
import hooks8 from '@/tools/featureFlags/conditionIdHooks'
import hooks9 from '@/tools/featureFlags/createFeatureFlagHooks'
import hooks10 from '@/tools/featureFlags/updateFeatureFlagHooks'
import hooks11 from '@/tools/groups/findGroupHooks'
import hooks12 from '@/tools/logs/groupByRedactionHooks'
import hooks13 from '@/tools/logs/queryLogsHooks'
import hooks14 from '@/tools/logs/redactCredentialsHooks'
import hooks15 from '@/tools/replay/sessionRecordingGetHooks'
import hooks16 from '@/tools/signals/inboxMySettingsHooks'
import type { ToolHooks } from '@/tools/tool-hooks'
import hooks17 from '@/tools/workflows/broadcastLinkHooks'
import hooks18 from '@/tools/workflows/dataSuggestionCreateHooks'
import hooks19 from '@/tools/workflows/testSenderNoteHooks'

export const GENERATED_TOOL_HOOKS: Record<string, ToolHooks<any>> = {
    'dataWarehouse/viewGetHooks': hooks0,
    'engineeringAnalytics/redactFailureLogsHooks': hooks1,
    'errorTracking/releaseMetadataHooks': hooks2,
    'experiments/createExperimentHooks': hooks3,
    'experiments/getExperimentHooks': hooks4,
    'experiments/launchExperimentHooks': hooks5,
    'experiments/listExperimentsHooks': hooks6,
    'experiments/updateExperimentHooks': hooks7,
    'featureFlags/conditionIdHooks': hooks8,
    'featureFlags/createFeatureFlagHooks': hooks9,
    'featureFlags/updateFeatureFlagHooks': hooks10,
    'groups/findGroupHooks': hooks11,
    'logs/groupByRedactionHooks': hooks12,
    'logs/queryLogsHooks': hooks13,
    'logs/redactCredentialsHooks': hooks14,
    'replay/sessionRecordingGetHooks': hooks15,
    'signals/inboxMySettingsHooks': hooks16,
    'workflows/broadcastLinkHooks': hooks17,
    'workflows/dataSuggestionCreateHooks': hooks18,
    'workflows/testSenderNoteHooks': hooks19,
}
