import { BuiltLogic, CreateStoreOptions, KeaPlugin, resetContext } from 'kea'
import { disposablesPlugin } from 'kea-disposables'
import { formsPlugin } from 'kea-forms'
import { loadersPlugin } from 'kea-loaders'
import { localStoragePlugin } from 'kea-localstorage'
import { routerPlugin } from 'kea-router'
import { subscriptionsPlugin } from 'kea-subscriptions'
import { waitForPlugin } from 'kea-waitfor'
import { windowValuesPlugin } from 'kea-window-values'
import posthog from 'posthog-js'

import { ApiError, isAccessDeniedError, isUnavailableEndpointError, shouldReportApiFailure } from 'lib/api-error'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import {
    addProjectIdIfMissing,
    ensureRoutablePathname,
    pathFromWindowToRoutes,
    stripTrailingSlashFromUrl,
    urlPatternOptions,
} from 'lib/utils/kea-router'
import { identifierToHuman } from 'lib/utils/strings'

/*
Actions for which we don't want to show error alerts,
mostly to avoid user confusion.
*/
const ERROR_FILTER_ALLOW_LIST = [
    'loadTagDefinitions',
    'loadTagDestinations',
    'loadTagMergePreview',
    'renameManagedTag',
    'mergeManagedTag',
    'deleteManagedTag',
    'loadRecommendations',
    'startAnalysis',
    'loadFacetValues', // Logs and tracing facets show an inline error icon on the failed facet.
    'fetchLogs', // Logs and tracing show a warning icon on the pane whose query failed.
    'fetchSpans',
    'fetchSparkline',
    'loadInboxSummary', // The inbox summary has an inline retry control.
    'loadOfflineExperiments', // Offline views provide inline retry states.
    'loadOfflineScorerOptions',
    'loadOfflineSuggestedScorers',
    'loadOfflineOverviewTrend',
    'loadOfflineExperiment',
    'loadOfflineSummaries',
    'loadOfflineItems',
    'completeOfflineExperiment',
    'loadOfflineItem',
    'loadOfflineItemPayload',
    'loadOfflineItemResults',
    'loadOfflineSelectedResult',
    'loadOfflineResultPayload',
    'loadOfflineHistoryDefinition',
    'loadOfflineHistoryVersions',
    'loadOfflineHistoryVersion',
    'loadOfflineHistoryPrimaryPage',
    'loadOfflineHistoryComparisonPage',
    'loadPreflight', // Gracefully handled if it fails
    'loadWarehouseOverviewHealthIssues', // The warehouse overview renders its own retry state
    'loadWarehouseOverviewRecentRuns', // The warehouse overview renders its own retry state
    'loadWarehouseOverviewJobStats', // The warehouse overview renders its own retry state
    'loadUser', // App won't load (unless loading from shared dashboards)
    'loadFunnels', // Special error handling on insights
    'authenticate', // Special error handling on login
    'signup', // Special error handling on login
    'loadLatestVersion',
    'loadBilling', // Gracefully handled if it fails
    'loadData', // Gracefully handled in the data table
    'loadRecordingMeta', // Gracefully handled in the recording player
    'loadSimilarIssues', // Gracefully handled in the similar issues list
    'resolveFingerprint', // Retried while the error finishes ingesting; the fingerprint scene surfaces its own state
    'saveEarlyAccessFeature', // Field-level errors handled in earlyAccessFeatureLogic
    'loadWaitlistResponsesCount', // Soft-fails to a dash on the features list when survey access is missing
    'loadFeatureFlagStatus', // The flag page just hides its stale banner when the verdict can't be loaded
    'loadExistingSubscription', // Background eligibility check for the dashboard subscribe nudge
    'loadFreeTierSubscriptionCount', // Background free-tier limit check for the dashboard subscribe nudge
    'sendNudgeNotification', // Background delivery request for the dashboard subscribe nudge
    'loadDataset', // Dataset scenes render their own retry state
    'loadDatasetItems', // Dataset scenes render their own retry state
    'loadDatasetRevisions', // Dataset scenes render their own retry state
    'loadDatasetItemDetails', // Dataset item modals render their own retry state
    'loadDatasetItemVersions', // Dataset item modals render their own retry state
    'exportDataset', // Dataset scenes render their own retry state
    'loadSelfDrivingEvaluationReports', // The self-driving eval table renders its own retry state
    'loadProductDataEvents',
    'loadInstallRequests', // Polled in the background on Settings → Integrations; the banner just stays hidden
    'loadPrChecks', // Polled in the Inbox report detail; the CI checks section renders its own error state
    'loadPrComments', // The Inbox report detail's PR comments section renders its own error state
    'loadCiStatuses', // Decorative CI glyphs polled by the Inbox list; a failure just leaves the pill without one
    'loadMonitoringSnapshot', // The managed warehouse Monitoring tab renders its own retry state
    'loadMonitoringSeries', // The managed warehouse Monitoring tab renders its own partial/error state
    'loadInstrumentationChecklist', // AI observability hides its checklist entirely rather than accusing a project on data it could not read
    'loadFullEmail', // Its failure listener shows a retry toast and closes the modal
    'addToPlaylist', // The replay collection popover toasts its own add failure
    'removeFromPlaylist', // The replay collection popover toasts its own remove failure
    'onPinnedChange', // The collection scene toasts its own pin/unpin failure
    'draftScannerFromGoal', // scannerWizardLogic's failure listener toasts and routes back to the goal questions
    'loadRunDiff', // The Wizard run drawer renders its own diff error banner with a retry
    'loadRunArtifacts', // The Wizard run drawer renders its own artifact error banner with a retry
    'loadRuns', // The Wizard runs table shows a persistent stale-data banner; a poll failure must not toast every 10s
    'checkForFirstCodeSend', // The first-send status line says its checks failed and offers a retry; a poll failure must not toast every 10s
    'loadRunDetails', // The Wizard run drawer shows a stale-state banner with a retry
    'cancelRunRequest', // wizardRunDetailsLogic shows its own cancel-failure toast
    'loadCoreMemory', // The PostHog AI memory setting renders its own load error banner with a retry
    'updateCoreMemory', // maxSettingsLogic's updateCoreMemoryFailure listener shows its own save-failure toast
    'loadSessionEventDeltas', // The experiment watch shelf renders the refusal, or the failure with a retry
    'loadLineage', // MetricLineagePanel renders every failure class itself, including the not-ready 404
    'loadSourceDocuments', // The knowledge source page renders its own retry banner for the indexed page list
    'refreshFeatureFlag', // featureFlagLogic's refreshFeatureFlagFailure listener shows a notice with a reload
    'loadTableDetails', // The model detail summary renders its own error state with a retry
    'loadIntegrationAccounts', // The source wizard's account picker shows the error under the field with a reconnect link
    'loadCredentialAccounts', // Fires while the user types credentials; the account picker shows the error under the field
    'loadEvalSuggestions', // The suggested evals list shows its own retry line
    'loadEvalSuggestionEstimate', // The judge suggestion confirm shows the estimate error and still lets the user add the eval
]

/*
Like ERROR_FILTER_ALLOW_LIST, but for an action name that other logics also use. Only the logic
whose path is given here handles its own failures, so the same action elsewhere still toasts.
*/
const ERROR_FILTER_ALLOW_LIST_BY_LOGIC_PATH: Record<string, string> = {
    loadRelease: 'products.notebooks.appBuilder.notebookAppViewerLogic',
    refresh: 'products.notebooks.appBuilder.notebookAppViewerLogic',
    loadRetention: 'products.ai_observability.frontend.datasets.datasetRetentionLogic',
    extendRetention: 'products.ai_observability.frontend.datasets.datasetRetentionLogic',
    loadFeatureFlag: 'scenes.feature-flags.featureFlagLogic', // A retry banner, or a retry toast once the flag is on screen
    loadTopReports: 'scenes.project-homepage.today.todayLogic',
    loadMatrix: 'products.customer_analytics.accountDotMatrixTileLogic',
    loadHighlights: 'scenes.project-homepage.today.todayHighlightsLogic',
    loadFullReport: 'scenes.project-homepage.today.todayReportLogic',
    loadPage: 'scenes.project-homepage.today.todayReportLogic',
    loadReportDiff: 'scenes.inbox.logics.inboxReportDetailLogic',
    loadMembers: 'products.replay_vision.frontend.replay_scanners.highlightFeedGroupLogic', // The feed card shows its own retry
    loadTraceSpans: 'products.tracing.frontend.components.TraceDialog.traceDialogLogic', // The dialog shows its own retry
    loadTransactionalEmailOptions: 'products.workflows.frontend.Transactional.webhooks.deliveryWebhooksLogic',
    loadImpact: 'products.workflows.frontend.Transactional.impact.emailImpactLogic', // The funnel card shows its own retry
    loadBroadcast: 'products.workflows.frontend.Broadcasts.broadcastWizardLogic', // The logic toasts its own load failure
    // The import window shows the refusal, and the run list keeps polling with its own retry
    startImport: 'products.workflows.providerImportLogic',
    loadImportRuns: 'products.workflows.providerImportLogic',
    fetchMatchingCounts: 'products.tracing.frontend.tracingDataLogic', // The matching-count label is hidden when the count fails
    loadPreview: 'products.metrics.frontend.components.metricVariableEditorLogic', // The variable editor shows the error under the preview
    loadSiteSnapshot: 'products.surveys.draftReview.surveySiteSnapshotLogic', // The preview falls back to its generic frame
    // The warehouse console pages render each failure inline with a retry, and the running list and workload poll every 10 to 15 seconds
    loadRunning: 'products.data_warehouse.frontend.scenes.WarehouseQueriesScene.warehouseQueriesLogic',
    loadHistory: 'products.data_warehouse.frontend.scenes.WarehouseQueriesScene.warehouseQueriesLogic',
    loadMoreHistory: 'products.data_warehouse.frontend.scenes.WarehouseQueriesScene.warehouseQueriesLogic',
    loadOverviewUsage: 'products.data_warehouse.frontend.scenes.WarehouseOverviewScene.warehouseConsoleOverviewLogic',
    loadWorkload: 'products.data_warehouse.frontend.scenes.WarehouseOverviewScene.warehouseConsoleOverviewLogic',
    loadUsage: 'products.data_warehouse.frontend.scenes.WarehouseUsageScene.warehouseUsageLogic',
    loadSettings: 'products.data_warehouse.frontend.scenes.WarehouseUsageScene.warehouseUsageLogic',
    loadStorage: 'products.data_warehouse.frontend.scenes.WarehouseStorageScene.warehouseStorageLogic',
    loadLogins: 'products.data_warehouse.frontend.scenes.WarehouseAccessScene.warehouseLoginsLogic',
    // The console Performance tab and the warehouse data pages show each failure inline with a retry, and both poll
    loadMonitoringSeries: 'scenes.data-warehouse.scene.managedWarehouseTrinoMonitoringLogic',
    loadMonitoringSnapshot: 'scenes.data-warehouse.scene.managedWarehouseTrinoMonitoringLogic',
    loadManagedWarehouseDataStatus: 'scenes.data-warehouse.scene.managedWarehouseDataStatusLogic',
    // The prompts view shows its own error
    loadAeoPrompts: 'products.webAnalytics.contentAutopilot.contentAutopilotPromptsLogic',
    // The AI visibility filter bar shows a retry in place of the topic filter
    loadPromptTopics: 'products.webAnalytics.contentAutopilot.aiVisibilityTopicsLogic',
    // The prompt detail modal shows an error state for each section it loads
    loadAeoPrompt: 'products.webAnalytics.contentAutopilot.contentAutopilotPromptDetailLogic',
    loadAeoPromptStats: 'products.webAnalytics.contentAutopilot.contentAutopilotPromptDetailLogic',
    loadAeoPromptLatestChecks: 'products.webAnalytics.contentAutopilot.contentAutopilotPromptDetailLogic',
    loadAeoPromptChecks: 'products.webAnalytics.contentAutopilot.contentAutopilotPromptDetailLogic',
    // The brand page shows its own not-found and error states, and leaves out the picker when the brands don't load
    loadDetail: 'products.webAnalytics.contentAutopilot.contentAutopilotBrandDetailLogic',
    loadPickerBrands: 'products.webAnalytics.contentAutopilot.contentAutopilotBrandDetailLogic',
    // llmProviderKeysLogic toasts each of these failures itself, or shows a rejected field under its input
    loadProviderKeys: 'products.ai_observability.settings.llmProviderKeysLogic',
    loadEvaluationConfig: 'products.ai_observability.settings.llmProviderKeysLogic',
    createProviderKey: 'products.ai_observability.settings.llmProviderKeysLogic',
    updateProviderKey: 'products.ai_observability.settings.llmProviderKeysLogic',
    deleteProviderKey: 'products.ai_observability.settings.llmProviderKeysLogic',
    loadTrace: 'products.ai_observability.frontend.redesign.trace.traceViewLogic', // The trace view shows the error in its panel
    loadEvaluationResults: 'products.ai_observability.frontend.redesign.trace.traceViewLogic', // The trace view's Evals tab shows the error
    loadClusters: 'products.ai_observability.frontend.redesign.trace.traceClustersLogic', // The trace view hides the clusters chip
    loadTraceFeedback: 'products.ai_observability.frontend.redesign.trace.traceFeedbackLogic', // The trace view's Feedback mode shows the error
    loadSearchResults: 'products.ai_observability.frontend.redesign.trace.traceSearchLogic', // The trace view's search box shows the error
    loadReviewStatus: 'products.ai_observability.frontend.redesign.trace.traceReviewLogic', // The trace view keeps the last review state and disables the review actions
    // The trace view's Summary mode shows the error
    loadSummary: 'products.ai_observability.frontend.redesign.trace.traceSummaryLogic',
    requestSummary: 'products.ai_observability.frontend.redesign.trace.traceSummaryLogic',
    loadDistributedTraces: 'products.ai_observability.frontend.redesign.trace.traceDistributedTraceLogic', // The trace view shows no distributed trace links when the read fails
    loadTracePullRequest: 'products.ai_observability.frontend.redesign.trace.traceGitPullRequestLogic', // The trace view's git chip stays plain when the read fails
    loadTracesPage: 'products.ai_observability.frontend.redesign.traces.tracesListLogic', // The traces list shows the error, or toasts its own when rows stay on screen
    loadMetrics: 'products.ai_observability.frontend.redesign.home.homeLogic', // Home shows the error, or the range banner
    loadDashboardId: 'products.ai_observability.frontend.redesign.home.homeLogic', // Home hides the dashboard link
    loadExpensivePeoplePage: 'products.ai_observability.frontend.redesign.home.homeLogic', // Home's most expensive users section shows the error with a retry
    loadToReview: 'products.ai_observability.frontend.redesign.home.homeToReviewLogic', // Home's To review section shows the error with a retry, or its no access message
    loadEvalsToInspect: 'products.ai_observability.frontend.redesign.home.homeEvalsLogic', // Home's Evals to inspect section shows the error with a retry, or its no access message
    loadLatestClusterRun: 'products.ai_observability.frontend.redesign.home.homeTopicsLogic', // Home's Top topics section shows the error with a retry, or its no access message
    loadSessionsPage: 'products.ai_observability.frontend.redesign.sessions.sessionsListLogic', // The sessions list shows the error, or toasts its own when rows stay on screen
    loadErrorsPage: 'products.ai_observability.frontend.redesign.errors.errorsListLogic', // The errors list shows the error or the range banner, or toasts its own when rows stay on screen
    loadErrorNewCount: 'products.ai_observability.frontend.redesign.errors.errorNewCountLogic', // The New chip shows a failure mark
    loadEntityDetail: 'products.ai_observability.frontend.redesign.diagnostics.diagnosticsDrawerLogic', // The error and tool drawers show the failure with a retry, or the range too long message
    loadErrorRecentTraces: 'products.ai_observability.frontend.redesign.errors.errorDrawerLogic', // The error drawer shows the failure with a retry
    loadToolsPage: 'products.ai_observability.frontend.redesign.tools.toolsListLogic', // The tools list shows the error or the range banner, or toasts its own when rows stay on screen
    loadToolRecentFailures: 'products.ai_observability.frontend.redesign.tools.toolDrawerLogic', // The tool drawer shows the failure with a retry
    loadToolRecentCalls: 'products.ai_observability.frontend.redesign.tools.toolDrawerLogic', // The tool drawer shows the failure with a retry
    loadPeoplePage: 'products.ai_observability.frontend.redesign.people.peopleListLogic', // The people list shows the error, or toasts its own when rows stay on screen
    loadPeopleNewCount: 'products.ai_observability.frontend.redesign.people.peopleNewCountLogic', // The New chip shows a failure mark
    loadPersonDetail: 'products.ai_observability.frontend.redesign.people.personDrawerLogic', // The person drawer shows the failure with a retry
    loadPersonRecentTraces: 'products.ai_observability.frontend.redesign.people.personDrawerLogic', // The person drawer shows the failure with a retry
    loadPersonRecentSessions: 'products.ai_observability.frontend.redesign.people.personDrawerLogic', // The person drawer shows the failure with a retry
    loadConversationPage: 'products.ai_observability.frontend.redesign.sessions.sessionConversationLogic', // The conversation shows the error in place, with a retry
    loadTraceStepItem: 'scenes.ai-observability.saveToDatasetButtonLogic', // The add to dataset dropdown shows the error with a retry
    // Setup mode polls these every few seconds and shows its own retry text, so a toast per poll would stack up
    loadRecentCalls: 'products.mcp_analytics.frontend.setupMode.mcpSetupModeLogic',
    loadServerTools: 'products.mcp_analytics.frontend.setupMode.mcpSetupModeLogic',
    // The CI cost tile shows its own retry, and a pull request the source lacks already fails the whole page
    loadPrCost: 'products.engineering_analytics.frontend.scenes.pullRequestDetailLogic',
    // The submission page shows its own retry, and the floating request card stays hidden when the read fails
    loadSubmission: 'products.agent_transcripts.frontend.agentTranscriptSubmissionLogic',
    // The logic toasts every failure itself, including network errors that have no HTTP status
    setIssueSummariesEnabled:
        'products.error_tracking.scenes.ErrorTrackingConfigurationScene.ai_features.aiFeaturesSettingsLogic',
    loadAutoResolveSettings:
        'products.error_tracking.scenes.ErrorTrackingConfigurationScene.auto_resolve.autoResolveSettingsLogic',
    // Self-driving spaces shell and section tabs render each failure inline with a retry or access message
    loadSpaces: 'products.signals.spaces.spacesListLogic',
    loadSpace: 'products.signals.spaces.spaceLogic',
    loadContext: 'products.signals.spaces.context.spaceContextLogic',
    loadMemory: 'products.signals.spaces.context.spaceContextLogic',
    loadNeedsYouReports: 'products.signals.spaces.overview.spaceOverviewLogic',
    loadMoreNeedsYouReports: 'products.signals.spaces.overview.spaceOverviewLogic',
    loadProposedSpecs: 'products.signals.spaces.overview.spaceOverviewLogic',
    loadMoreProposedSpecs: 'products.signals.spaces.overview.spaceOverviewLogic',
    loadRecentReports: 'products.signals.spaces.overview.spaceOverviewLogic',
    loadInsightOptions: 'products.signals.spaces.overview.spaceOverviewLogic',
    loadScouts: 'products.signals.spaces.scouts.spaceScoutsLogic',
    loadAllProjectScouts: 'products.signals.spaces.scouts.spaceScoutsLogic',
    loadLatestRuns: 'products.signals.spaces.scouts.spaceScoutsLogic',
    loadSpecs: 'products.signals.spaces.specs.spaceSpecsLogic',
    loadSpecDetail: 'products.signals.spaces.specs.spaceSpecsLogic',
}

// A keyed logic's path ends with its key, so match the owner path as a prefix.
function isOwnedByLogic(
    owners: Record<string, string | readonly string[]>,
    actionKey: string,
    logicPath: string
): boolean {
    const ownerPaths = owners[actionKey]
    if (!ownerPaths) {
        return false
    }
    return (typeof ownerPaths === 'string' ? [ownerPaths] : ownerPaths).some(
        (ownerPath) => logicPath === ownerPath || logicPath.startsWith(`${ownerPath}.`)
    )
}

function isErrorSelfHandledByLogic(actionKey: string, logicPath: string): boolean {
    return isOwnedByLogic(ERROR_FILTER_ALLOW_LIST_BY_LOGIC_PATH, actionKey, logicPath)
}

/*
Write actions that show their own friendly message for access-denied 403s
(code `permission_denied`), so the generic toast would be a duplicate.
Unlike ERROR_FILTER_ALLOW_LIST, this only suppresses access-denied errors;
other failures on these actions still toast.
*/
const ACCESS_DENIED_SELF_HANDLED = new Set(['saveFeatureFlag'])

/*
Load actions whose own UI renders the missing resource, so a 404 from them is a state the app
expects rather than a defect worth filing. `shouldReportApiFailure` keeps a plain 404 reportable on
purpose, so each caller that degrades has to name itself here, next to the toast allow list above.
*/
const NOT_FOUND_SELF_HANDLED = new Set([
    'loadRecordingMeta', // The player renders RecordingNotFound off sessionRecordingMetaLogic's isNotFound
    'loadLineage', // A metric has no lineage node until the sync task runs; the panel says so and retries
    'loadOfflineExperiment', // Offline evaluation views render a stale or deleted link as an inline error
    'loadOfflineSummaries',
    'loadOfflineItems',
    'loadOfflineItem',
    'loadOfflineItemPayload',
    'loadOfflineItemResults',
    'loadOfflineSelectedResult',
    'loadOfflineResultPayload',
    'loadDatasetItemDetails', // The dataset item modal renders a deleted, stale, or foreign item as an inline error
    'loadDatasetItemVersions',
    'loadPluginConfig', // The legacy plugin page renders NotFound for a deleted or mistyped config id
])

// The same as NOT_FOUND_SELF_HANDLED, for an action name that other logics also use and do not handle.
const NOT_FOUND_SELF_HANDLED_BY_LOGIC_PATH: Record<string, string> = {
    // The workflow scene and the notebook node views that show the workflow render NotFound
    loadWorkflow: 'products.workflows.frontend.Workflows.workflowLogic',
    loadBroadcast: 'products.workflows.frontend.Broadcasts.broadcastWizardLogic',
    loadMetric: 'products.data_catalog.frontend.dataCatalogMetricSceneLogic',
    // The error and tool drawers say the error has no occurrences, or the tool no calls, in the selected range
    loadEntityDetail: 'products.ai_observability.frontend.redesign.diagnostics.diagnosticsDrawerLogic',
    // The AI visibility brand page says the brand isn't in the catalog
    loadDetail: 'products.webAnalytics.contentAutopilot.contentAutopilotBrandDetailLogic',
    // The space shell and specs drawer render missing spaces and specs inline
    loadSpace: 'products.signals.spaces.spaceLogic',
    loadSpecs: 'products.signals.spaces.specs.spaceSpecsLogic',
    loadSpecDetail: 'products.signals.spaces.specs.spaceSpecsLogic',
}

function isNotFoundSelfHandled(error: any, actionKey: string, logicPath: string): boolean {
    return (
        isUnavailableEndpointError(error) &&
        (NOT_FOUND_SELF_HANDLED.has(actionKey) ||
            isOwnedByLogic(NOT_FOUND_SELF_HANDLED_BY_LOGIC_PATH, actionKey, logicPath))
    )
}

/*
Write actions whose own logic toasts the duplicate-key 400 (code `unique` on attr `key`), so the
generic toast would be a second one. Owned by featureFlagLogic's saveFeatureFlagFailure listener.
*/
const DUPLICATE_KEY_SELF_HANDLED = new Set(['saveFeatureFlag'])

/*
Write actions whose own UI renders a validation 400 on these attrs under the field, so the
generic toast would be a second one. Every other failure on these actions still toasts.
Owned by inviteLogic's inviteFieldError reducer.
*/
const FIELD_ERROR_SELF_HANDLED: Record<string, Set<string>> = {
    inviteTeamMembers: new Set(['message', 'first_name']),
}

const HAS_DEPENDENTS_SELF_HANDLED = new Set(['deleteDataWarehouseSavedQuery'])

/*
Actions whose owning logic shows the server message of a validation 400, in a toast or inline. The
400 is a response to user input, such as a malformed CSV, so it is not reported as an exception.
Every other failure on these actions goes through the generic handling below.
*/
const VALIDATION_ERROR_SELF_HANDLED_BY_LOGIC_PATH: Record<string, string | readonly string[]> = {
    updateTable: 'products.dataWarehouse.selfManagedSourceLogic',
    setEnabled: 'scenes.subscriptions.subscriptionSceneLogic', // Toasts the refusal, or offers to take ownership
    // Shows the rejected field under its input, or toasts the rejection
    createProviderKey: 'products.ai_observability.settings.llmProviderKeysLogic',
    updateProviderKey: 'products.ai_observability.settings.llmProviderKeysLogic',
    loadMatrix: 'products.customer_analytics.accountDotMatrixTileLogic', // Shows SQL mistakes in the tile, so only 5xx are reported
    startImport: 'products.workflows.providerImportLogic', // Shows the refusal inside the import window
    // The evaluation preview shows why the server rejected the sampling, Hog code or judge setting
    loadSamples: 'products.ai_observability.frontend.evaluations.evaluationPreviewLogic',
    testRows: 'products.ai_observability.frontend.evaluations.evaluationPreviewLogic',
    runValidate: 'products.autoresearch.autoresearchNewLogic', // Shows why the server refused the model definition
    // Toasts why the source rejected the request, such as a database the user must make reachable
    loadSchemaIncrementalFields: [
        'products.dataWarehouse.schemaSceneLogic',
        'products.dataWarehouse.syncMethodModalLogic',
    ],
}

/*
Write actions whose own logic marks the form row when the backend rejects an existing member
(code `existing_member`). It is a validation result, so it is not reported as an exception.
Owned by inviteLogic's inviteTeamMembersFailure listener.
*/
const EXISTING_MEMBER_SELF_HANDLED = new Set(['inviteTeamMembers'])

/*
Loads whose owning logic renders these GitHub error codes inline, with a link to the GitHub integration settings.
The connection can't reach the PR's repository (404), or its installation is suspended or uninstalled (403).
Both are setup states, not defects. The backend raises the codes in products/signals/backend/views.py.
*/
const GITHUB_SETUP_ERROR_CODES = new Set(['github_repository_inaccessible', 'github_installation_unavailable'])
const GITHUB_SETUP_ERROR_SELF_HANDLED_BY_LOGIC_PATH: Record<string, string> = {
    loadReportDiff: 'scenes.inbox.logics.inboxReportDetailLogic',
    loadPrChecks: 'scenes.inbox.logics.inboxReportDetailLogic',
    loadPrComments: 'scenes.inbox.logics.inboxReportDetailLogic',
}

// projectLogic toasts a duplicate project name 409 from these actions.
const CONFLICT_SELF_HANDLED_BY_LOGIC_PATH: Record<string, string> = {
    createProject: 'scenes.projectLogic',
    updateCurrentProject: 'scenes.projectLogic',
}

/*
Loads whose owning logic renders a 403 of any code as an access-denied state and stops asking again.
A 403 can arrive without the `permission_denied` code, for example with an empty body, so
`shouldReportApiFailure` would still report it.
*/
const PIPELINE_OVERVIEW_LOGIC_PATH =
    'products.warehouse_sources.frontend.scenes.PipelineOverviewScene.pipelineOverviewSceneLogic'
const FORBIDDEN_SELF_HANDLED_BY_LOGIC_PATH: Record<string, string> = {
    loadJobStats: PIPELINE_OVERVIEW_LOGIC_PATH,
    loadRowsStats: PIPELINE_OVERVIEW_LOGIC_PATH,
    loadHealthIssues: PIPELINE_OVERVIEW_LOGIC_PATH,
    loadRecentRuns: PIPELINE_OVERVIEW_LOGIC_PATH,
}

function isExpectedFailureOwnedByLogic(error: any, actionKey: string, logicPath: string): boolean {
    if (GITHUB_SETUP_ERROR_CODES.has(error?.code)) {
        return isOwnedByLogic(GITHUB_SETUP_ERROR_SELF_HANDLED_BY_LOGIC_PATH, actionKey, logicPath)
    }
    if (error?.status === 403 && isOwnedByLogic(FORBIDDEN_SELF_HANDLED_BY_LOGIC_PATH, actionKey, logicPath)) {
        return true
    }
    return error?.status === 409 && isOwnedByLogic(CONFLICT_SELF_HANDLED_BY_LOGIC_PATH, actionKey, logicPath)
}

interface InitKeaProps {
    state?: Record<string, any>
    routerHistory?: any
    routerLocation?: any
    beforePlugins?: KeaPlugin[]
    replaceInitialPathInWindow?: boolean
    middleware?: CreateStoreOptions['middleware']
}

// Used in some tests to make life easier
let errorsSilenced = false

export function silenceKeaLoadersErrors(): void {
    errorsSilenced = true
}

export function resumeKeaLoadersErrors(): void {
    errorsSilenced = false
}

export function initKea({
    routerHistory,
    routerLocation,
    beforePlugins,
    replaceInitialPathInWindow,
    middleware = [],
}: InitKeaProps = {}): void {
    const plugins = [
        ...(beforePlugins || []),
        disposablesPlugin,
        localStoragePlugin(),
        windowValuesPlugin({ window: window }),
        routerPlugin({
            history: routerHistory,
            location: routerLocation,
            urlPatternOptions,
            pathFromRoutesToWindow: (path) => {
                return addProjectIdIfMissing(path)
            },
            transformPathInActions: (path) => {
                // Runs before kea-router's `decodeURI(pathname)` on every navigation (initial
                // load, push/replace, popstate). Keep the path decodable so a malformed `%`
                // routes to 404 instead of crashing the router.
                // Drop the trailing slash here too, so the router's location matches the path
                // `pathFromWindowToRoutes` matches routes against. The address bar is then
                // corrected by a silent `replaceState` on mount, rather than by a second
                // navigation that runs every `urlToAction` of the scene again.
                return addProjectIdIfMissing(stripTrailingSlashFromUrl(ensureRoutablePathname(path)))
            },
            pathFromWindowToRoutes,
            replaceInitialPathInWindow:
                typeof replaceInitialPathInWindow === 'undefined' ? true : replaceInitialPathInWindow,
        }),
        formsPlugin,
        loadersPlugin({
            onFailure({
                error,
                reducerKey,
                actionKey,
                logic,
            }: {
                error: any
                reducerKey: string
                actionKey: string
                logic: BuiltLogic
            }) {
                // A request aborted by us (superseded query, unmount, manual cancel) is not a
                // failure — don't toast, log, or report it.
                if (error?.name === 'AbortError') {
                    return
                }
                // Toast if it's a fetch error or a specific API update error
                const isLoadAction = typeof actionKey === 'string' && /^(load|get|fetch)[A-Z]/.test(actionKey)
                // Access-denied 403s (code `permission_denied`) are suppressed only where the
                // owning UI surfaces them itself: load actions (AccessDenied scene gates) and the
                // self-handled write actions above. Other writes keep the generic toast, since
                // most write flows have no failure handling of their own. Read-only impersonation
                // uses the distinct `impersonation_read_only` code, which apiStatusLogic toasts only
                // when a click, an Enter key press, or a form submit started the request.
                const isAccessDenied =
                    isAccessDeniedError(error) && (isLoadAction || ACCESS_DENIED_SELF_HANDLED.has(String(actionKey)))
                const isSelfHandledValidationError =
                    error?.status === 400 &&
                    isOwnedByLogic(VALIDATION_ERROR_SELF_HANDLED_BY_LOGIC_PATH, actionKey, logic.pathString)
                if (
                    !ERROR_FILTER_ALLOW_LIST.includes(actionKey) &&
                    !isErrorSelfHandledByLogic(actionKey, logic.pathString) &&
                    error?.status !== undefined &&
                    ![200, 201, 204, 401, 409].includes(error.status) && // 401 is handled by api.ts and the userLogic; 409 conflict flows surface their own UI
                    !(isLoadAction && error.status === 403) && // 403 access denied is handled by sceneLogic gates
                    !isAccessDenied
                ) {
                    let errorMessage = error.detail || error.statusText
                    const isTwoFactorError =
                        error.code === 'two_factor_setup_required' || error.code === 'two_factor_verification_required'
                    const isSensitiveActionError = error.code === 'sensitive_action_required_reauth'
                    // Only the 403 access-block gets the dedicated toast in apiStatusLogic; a 400
                    // with this code is form validation (e.g. inviting an outside-domain email)
                    // and must keep the generic error toast.
                    const isVerifiedDomainError = error.code === 'verified_domain_required' && error.status === 403
                    const isReadOnlyImpersonationError = error.code === 'impersonation_read_only'
                    const isFeatureFlagDuplicateKey =
                        error.code === 'unique' &&
                        error.attr === 'key' &&
                        DUPLICATE_KEY_SELF_HANDLED.has(String(actionKey))
                    const isHasDependentsError =
                        error.code === 'has_dependents' && HAS_DEPENDENTS_SELF_HANDLED.has(String(actionKey))
                    const isSelfHandledFieldError =
                        error.status === 400 && !!FIELD_ERROR_SELF_HANDLED[String(actionKey)]?.has(error.attr)

                    if (!errorMessage && error.status === 404) {
                        errorMessage = 'URL not found'
                    }
                    // Reword the default raw-seconds throttle detail via Retry-After; keep custom messages.
                    if (
                        error.status === 429 &&
                        typeof errorMessage === 'string' &&
                        errorMessage.startsWith('Request was throttled')
                    ) {
                        errorMessage = `Rate limit exceeded. Please try again ${error.formattedRetryAfter}.`
                    }
                    if (
                        isTwoFactorError ||
                        isSensitiveActionError ||
                        isVerifiedDomainError ||
                        isReadOnlyImpersonationError ||
                        isFeatureFlagDuplicateKey ||
                        isHasDependentsError ||
                        isSelfHandledFieldError ||
                        isSelfHandledValidationError
                    ) {
                        // These are handled by their own dedicated toasts elsewhere.
                        errorMessage = null
                    }
                    if (errorMessage) {
                        lemonToast.error(`${identifierToHuman(actionKey)} failed: ${errorMessage}`)
                    }
                }
                // Cooperative cancellation (an aborted fetch, or a query superseded via
                // `abortController.abort('new query started')` as in the logs/tracing data
                // logics) is expected control flow, not a failure worth logging or reporting.
                const isCancellation =
                    error?.name === 'AbortError' ||
                    error === 'new query started' ||
                    error?.message === 'new query started'
                if (isCancellation) {
                    return
                }
                if (!errorsSilenced) {
                    console.error({ error, reducerKey, actionKey })
                }
                const isSelfHandledNotFound = isNotFoundSelfHandled(error, String(actionKey), logic.pathString)
                const isSelfHandledExistingMember =
                    error?.code === 'existing_member' && EXISTING_MEMBER_SELF_HANDLED.has(String(actionKey))
                if (
                    shouldReportApiFailure(error) &&
                    logic.props.captureQueryTelemetry !== false &&
                    !isSelfHandledNotFound &&
                    !isSelfHandledExistingMember &&
                    !isExpectedFailureOwnedByLogic(error, actionKey, logic.pathString) &&
                    !isSelfHandledValidationError
                ) {
                    if (error instanceof ApiError && error.requestId) {
                        // The request id joins the exception to the backend logs of the request that failed.
                        posthog.captureException(error, { http_request_id: error.requestId })
                    } else {
                        posthog.captureException(error)
                    }
                }
            },
        }),
        subscriptionsPlugin,
        waitForPlugin,
    ]

    if ((window as any).__REDUX_DEVTOOLS_EXTENSION__) {
        // oxlint-disable-next-line no-console
        console.log('NB Redux Dev Tools are disabled on PostHog. See: https://github.com/PostHog/posthog/issues/17482')
    }

    resetContext({
        plugins: plugins,
        createStore: {
            middleware,
            // Disable redux dev-tools's compose by passing `compose` from redux directly
            compose: ((...funcs: any[]) => {
                if (funcs.length === 0) {
                    return <T>(arg: T) => arg
                }
                if (funcs.length === 1) {
                    return funcs[0]
                }
                return funcs.reduce(
                    (a, b) =>
                        (...args: any) =>
                            a(b(...args))
                )
            }) as any,
        },
    })
}
