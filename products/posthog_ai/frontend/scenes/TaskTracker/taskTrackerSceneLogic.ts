import { MakeLogicType, actions, connect, events, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import { router, urlToAction } from 'kea-router'
import posthog from 'posthog-js'

import { lemonToast } from '@posthog/lemon-ui'

import { ApiError } from 'lib/api-error'
import { FEATURE_FLAGS } from 'lib/constants'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { type FeatureFlagsSet, featureFlagLogic, revokePostHogAIAccess } from 'lib/logic/featureFlagLogic'
import { uuid } from 'lib/utils/dom'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { projectLogic } from 'scenes/projectLogic'
import { urls } from 'scenes/urls'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { type AttachedContextItem, attachedContextItemKey } from '~/layout/ai/attachedContext'
import { attachedContextLogic } from '~/layout/ai/attachedContextLogic'
import { type ContextChip, contextChip } from '~/layout/ai/chatContextChips'
import { stashPendingAiPrompt } from '~/layout/ai/pendingAiPrompt'
import { runnerPanelLogic } from '~/layout/ai/runnerPanelLogic'
import type { ActiveCreation } from '~/layout/ai/runnerPanelLogic'
import { todaySpacesLogic } from '~/layout/today/todaySpacesLogic'

import { codeInvitesCheckAccessRetrieve, tasksCreate, tasksRunCreate } from 'products/tasks/frontend/generated/api'
import {
    type ClaudeTaskRunCreateSchemaApi,
    type CodexTaskRunCreateSchemaApi,
    InitialPermissionModeEnumApi,
    type LegacyDesktopAccessResponseApi,
    type TasksTaskDefaultsApi,
    ModelAccessEnumApi,
    type ModelChoiceApi,
    TaskOriginProductEnumApi,
    ReasoningEffortEnumApi,
    type SandboxCustomImageDTOApi,
    type SandboxEnvironmentDTOApi,
    type TaskCreateApi,
    TaskExecutionModeEnumApi,
    type WarmTaskRequestApi,
    WarmTaskRequestOriginProductEnumApi,
} from 'products/tasks/frontend/generated/api.schemas'
import type { TasksUserConfigResponseApi } from 'products/tasks/frontend/generated/api.schemas'

import type { IntegrationType } from '../../../../../frontend/src/types'
import { runStreamLogic } from '../../api/logics'
import type { SuggestionGroup, SuggestionItem } from '../../api/primitives'
import { DEFAULT_HEADLINES, pickHeadline } from '../../api/primitives'
import { chatContextLogic, chatSendItems } from '../../logics/chatContextLogic'
import {
    CodexBillingUnresolvedError,
    codexBillingLogic,
    codexModelAccessForRun,
    usesChatGptPlan,
} from '../../logics/codexBillingLogic'
import { composerAttachmentsLogic } from '../../logics/composerAttachmentsLogic'
import { composerOverrideLogic } from '../../logics/composerOverrideLogic'
import type { ComposerOverride } from '../../logics/composerOverrideLogic'
import { composerSeedLogic } from '../../logics/composerSeedLogic'
import type { ComposerSeed } from '../../logics/composerSeedLogic'
import { modelCatalogueLogic } from '../../logics/modelCatalogueLogic'
import { runCancellationLogic } from '../../logics/runCancellationLogic'
import { runInteractionLogic, type RunContinuationHandoff } from '../../logics/runInteractionLogic'
import { taskDefaultsLogic } from '../../logics/taskDefaultsLogic'
import { taskRunDefaultsLogic } from '../../logics/taskRunDefaultsLogic'
import { tasksLogic } from '../../logics/tasksLogic'
import { taskWarmLogic } from '../../logics/taskWarmLogic'
import type { WarmLease, WarmSubmission } from '../../logics/taskWarmLogic'
import type { TaskWarmRequest } from '../../logics/taskWarmLogic'
import { toolStreamEventsLogic } from '../../logics/toolStreamEventsLogic'
import { welcomeOverrideLogic } from '../../logics/welcomeOverrideLogic'
import type { RepositoryConfig, Task } from '../../types/taskTypes'
import type { TaskListParams } from '../../types/taskTypes'
import { capturePromptSent, captureTaskRunStarted } from '../../utils/agentRunAnalytics'
import { uploadRunAttachments, uploadStagedTaskAttachments } from '../../utils/artifactUpload'
import { rememberAttachmentPreview } from '../../utils/attachmentPreviews'
import type { PendingAttachment } from '../../utils/attachments'
import { type CloudTargetIds, cloudTargetIds, isMissingCloudTarget } from '../../utils/cloudTargets'
import {
    buildRunCreateRequest,
    buildServerResolvedRunCreateRequest,
    DEFAULT_COMPOSER_MODEL,
    getRuntimeAdapterForModel,
    resolveEffortForModel,
} from '../../utils/composerModels'
import { DEFAULT_COMPOSER_MODE, getModesForRuntimeAdapter, type PermissionMode } from '../../utils/composerModes'
import { wrapWithPosthogContext } from '../../utils/posthogContextBlock'
import { submitWithWarmRunRetry } from '../../utils/warmRunSubmission'

export type { ActiveCreation } from '~/layout/ai/runnerPanelLogic'

class CloudTargetUnresolvedError extends Error {}

export interface TaskCreateForm {
    description: string
    seedContextItems?: AttachedContextItem[]
    repositoryConfig: RepositoryConfig
    /** null = no explicit pick; the run launches with the server-resolved default (user preference
     * over project default, else the built-in composer default). An explicit pick applies to this
     * run only — the form resets to null after submit. */
    model: string | null
    reasoningEffort: ReasoningEffortEnumApi | null
    permissionMode: PermissionMode
    cloudTarget?: string | null
}

// The slice of the repo picker we remember across visits. Branch is deliberately excluded — on restore we
// want the branch picker to re-derive the repo's actual default branch (from the GitHub API), not pin a stale one.
export type PersistedRepositoryConfig = Pick<RepositoryConfig, 'integrationId' | 'repository'>

// `panelId` is set only by an embedded instance (e.g. Max's side panel runner), which mounts this logic
// under its own key rather than the scene's default singleton. Embedded instances stay in place on submit
// (no `/tasks/:id` navigation — the host renders the run from `activeCreation` itself) and ignore the scene's
// `urlToAction` cleanup (main-app navigation must never release a side panel's in-flight creation).
export interface TaskTrackerSceneLogicProps {
    panelId?: string
    /** Context exclusive to an embedded runner. */
    contextItems?: AttachedContextItem[]
    composerOverride?: ComposerOverride
    welcomeHeadlines?: string[]
    /** Tasks channel that owns every task this composer creates. */
    channelId?: string
    /** Repository the composer starts from instead of the last-used one. The user can still change it. */
    initialRepositoryConfig?: PersistedRepositoryConfig
    /** Called with the created task's id after its run starts, so the host can open or list it. */
    onTaskCreated?: (taskId: string) => void
}

const LAST_REPOSITORY_CONFIG_STORAGE_KEY = 'posthog_ai.tasks.lastRepositoryConfig'
const DEFAULT_REPOSITORY_CONFIG_STORAGE_KEY = 'posthog_ai.tasks.defaultRepositoryConfig'

function takeSeedHandoffId(cache: Record<string, any>, description: string): string | undefined {
    const handoff: { id: string; prompt: string } | undefined = cache.seedHandoff
    cache.seedHandoff = undefined
    return handoff?.prompt.trim() === description ? handoff.id : undefined
}

/**
 * The page a pending creation belongs to, before the created task has an id to compare against.
 *
 * `/ai` selects a task or a chat through the query string, so the pathname alone can't tell that the user
 * opened a different one. `ask` is deliberately left out: the composer seed strips it from the URL as the
 * seeded creation starts, and reading that as navigation would release the creation it just opened.
 */
function creationRouteKey(pathname: string, searchParams: Record<string, any>): string {
    return `${pathname}|${searchParams.task ?? ''}|${searchParams.chat ?? ''}`
}

/**
 * The warm request for the current composer selection, or `null` when this selection can't be warmed.
 *
 * A repo-scoped warm must already know its branch: the backend matches branch as a `None`-normalized
 * exact value, so warming while `GitHubBranchCombobox` is still resolving the repo's default would
 * book a sandbox on `null` and then miss on submit. Repo-less drafts carry `null` on both sides and
 * warm immediately. Warm sandboxes are GitHub-only, so a GitLab project never warms.
 */
function buildWarmRequest(
    form: TaskCreateForm,
    catalogue: ModelChoiceApi[],
    // The displayed selection, not the raw form pick: a partially pinned form still warms on
    // exactly the triple the submit will send.
    displayModel: string,
    displayEffort: ReasoningEffortEnumApi,
    cloudTarget: CloudTargetIds
): WarmTaskRequestApi | null {
    const { repositoryConfig, model, reasoningEffort, permissionMode } = form
    if (repositoryConfig.repositoryIntegrationId || (repositoryConfig.repository && !repositoryConfig.branch)) {
        return null
    }
    const base = {
        repository: repositoryConfig.repository ?? null,
        github_integration: repositoryConfig.integrationId ?? null,
        branch: repositoryConfig.branch ?? null,
        origin_product: WarmTaskRequestOriginProductEnumApi.PosthogAi,
        ...cloudTarget,
    }
    // An untouched selection warms without the triple, mirroring the submit: the backend
    // resolves the stored default for provisioning and matching alike, so both sides agree
    // whatever the defaults fetch has or hasn't returned yet.
    if (!model && !reasoningEffort) {
        return {
            ...base,
            initial_permission_mode: permissionMode as WarmTaskRequestApi['initial_permission_mode'],
        }
    }
    const runRequest = buildRunCreateRequest(catalogue, displayModel, displayEffort, permissionMode, {
        branch: repositoryConfig.branch ?? null,
    })
    if (!('runtime_adapter' in runRequest)) {
        return null
    }
    return {
        ...base,
        runtime_adapter: runRequest.runtime_adapter,
        model: runRequest.model,
        reasoning_effort: runRequest.reasoning_effort,
        initial_permission_mode: runRequest.initial_permission_mode,
    }
}

const EMPTY_TASK_FORM: TaskCreateForm = {
    description: '',
    repositoryConfig: {
        integrationId: undefined,
        repository: undefined,
    },
    model: null,
    reasoningEffort: null,
    permissionMode: DEFAULT_COMPOSER_MODE,
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface taskTrackerSceneLogicValues {
    dataProcessingAccepted: boolean // aiConsentLogic
    dismissedGroups: Record<string, true> // attachedContextLogic
    dismissedKeys: Record<string, true> // attachedContextLogic
    chips: ContextChip[] // chatContextLogic
    pageItems: AttachedContextItem[] // chatContextLogic
    picks: AttachedContextItem[] // chatContextLogic
    stagedAttachments: PendingAttachment[] // composerAttachmentsLogic
    composerOverride: ComposerOverride | null // composerOverrideLogic
    seed: ComposerSeed | null // composerSeedLogic
    featureFlags: FeatureFlagsSet // featureFlagLogic
    githubIntegrations: IntegrationType[] // integrationsLogic
    integrations: IntegrationType[] | null // integrationsLogic
    catalogue: ModelChoiceApi[] // modelCatalogueLogic
    currentProjectId: number | null // projectLogic
    activeCreation: ActiveCreation | null // runnerPanelLogic
    historyExpanded: boolean // runnerPanelLogic
    defaultCloudTargetSaving: boolean // taskDefaultsLogic
    taskDefaults: TasksTaskDefaultsApi | null // taskDefaultsLogic
    defaultEffort: string | null // taskRunDefaultsLogic
    defaultModel: string | null // taskRunDefaultsLogic
    defaultRuntimeAdapter: string | null // taskRunDefaultsLogic
    defaultsResolved: boolean // taskRunDefaultsLogic
    warmLease: WarmLease | null // taskWarmLogic
    repositories: string[] // tasksLogic
    taskListParams: TaskListParams // tasksLogic
    tasks: Task[] // tasksLogic
    overrideHeadlines: string[] | null // welcomeOverrideLogic
    activeSuggestionGroup: SuggestionGroup | null
    autoPublishCloudRuns: boolean
    cloudTargetEnabled: boolean
    composerAdapter: string
    composerFocused: boolean
    consentBlocked: boolean
    customImages: SandboxCustomImageDTOApi[] | null
    defaultRepositoryConfig: PersistedRepositoryConfig
    desktopAccess: LegacyDesktopAccessResponseApi | null
    desktopAccessLoading: boolean
    displayEffort: ReasoningEffortEnumApi
    displayHeadline: string
    displayModel: string
    effectiveComposerOverride: ComposerOverride | null
    effectiveRepositoryConfig: RepositoryConfig
    favoriteCloudTarget: string | null
    hasDesktopAccess: boolean
    headlineSeed: number
    isDefaultRepository: boolean
    isDefaultSelection: boolean
    isSubmittingTask: boolean
    newTaskData: TaskCreateForm
    permissionModePicked: boolean
    persistedRepositoryConfig: PersistedRepositoryConfig
    sandboxEnvironments: SandboxEnvironmentDTOApi[] | null
    seedChips: ContextChip[]
    selectedCloudTarget: string | null
    selectedCloudTargetIds: CloudTargetIds
    startsFromDefaultRepository: boolean
    startsInPlanMode: boolean
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface taskTrackerSceneLogicActions {
    contextDelivered: (
        taskId: string,
        items: AttachedContextItem[],
        fromNewChat?: boolean | undefined,
        wireItems?: AttachedContextItem[] | undefined
    ) => {
        fromNewChat: boolean
        items: AttachedContextItem[]
        taskId: string
        wireItems: AttachedContextItem[]
    } // attachedContextLogic
    dismissContext: (
        key: string,
        dismissGroup?: string | undefined
    ) => {
        dismissGroup: string | undefined
        key: string
    } // attachedContextLogic
    removePickedItem: (
        key: string,
        taskId?: string | undefined
    ) => {
        key: string
        taskId: string
    } // attachedContextLogic
    addFiles: (files: File[]) => {
        files: File[]
    } // composerAttachmentsLogic
    removeAttachments: (ids: string[]) => {
        ids: string[]
    } // composerAttachmentsLogic
    setUploading: (uploading: boolean) => {
        uploading: boolean
    } // composerAttachmentsLogic
    consumeSeed: () => {
        value: true
    } // composerSeedLogic
    setSeed: (seed: ComposerSeed) => {
        seed: ComposerSeed
    } // composerSeedLogic
    loadIntegrationsSuccess: (
        integrations: IntegrationType[],
        payload?: any
    ) => {
        integrations: IntegrationType[]
        payload?: any
    } // integrationsLogic
    clearActiveCreation: () => {
        value: true
    } // runnerPanelLogic
    setActiveCreation: (creation: ActiveCreation) => {
        creation: ActiveCreation
    } // runnerPanelLogic
    setHistoryExpanded: (expanded: boolean) => {
        expanded: boolean
    } // runnerPanelLogic
    setStartupDraft: (draft: string) => {
        draft: string
    } // runnerPanelLogic
    toggleHistory: () => {
        value: true
    } // runnerPanelLogic
    saveDefaultCloudTarget: (
        cloudTarget: string | null,
        previous: string | null
    ) => {
        cloudTarget: string | null
        previous: string | null
    } // taskDefaultsLogic
    loadMyConfigSuccess: (
        myConfig: TasksUserConfigResponseApi | null,
        payload?: any
    ) => {
        myConfig: TasksUserConfigResponseApi | null
        payload?: any
    } // taskRunDefaultsLogic
    consumeWarm: (
        submission: WarmSubmission,
        runId: string | null
    ) => {
        runId: string | null
        submission: WarmSubmission
    } // taskWarmLogic
    noteDraft: (
        hasText: boolean,
        request: TaskWarmRequest,
        eligible?: boolean | undefined,
        focused?: boolean | undefined
    ) => {
        eligible: boolean
        focused: boolean
        hasText: boolean
        request: TaskWarmRequest
    } // taskWarmLogic
    prepareSubmit: (submission: WarmSubmission) => {
        submission: WarmSubmission
    } // taskWarmLogic
    releaseWarm: () => {
        value: true
    } // taskWarmLogic
    deleteTask: (args_0: { taskId: string }) => {
        taskId: string
    } // tasksLogic
    loadRepositories: () => any // tasksLogic
    loadTasks: (params?: TaskListParams | undefined) => TaskListParams // tasksLogic
    claimApplyBackTargets: (streamKey: string) => {
        streamKey: string
    } // toolStreamEventsLogic
    releaseApplyBackTargets: (streamKey: string) => {
        streamKey: string
    } // toolStreamEventsLogic
    applyComposerSeed: () => {
        value: true
    }
    applyDefaultPermissionMode: () => {
        value: true
    }
    applyPrefill: (
        prompt: string,
        mode?: PermissionMode
    ) => {
        mode: PermissionMode | undefined
        prompt: string
    }
    applySuggestion: (item: SuggestionItem) => {
        item: SuggestionItem
    }
    blockOnConsent: () => {
        value: true
    }
    clearConsentBlock: () => {
        value: true
    }
    loadDesktopAccess: () => any
    loadDesktopAccessFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadDesktopAccessSuccess: (
        desktopAccess: LegacyDesktopAccessResponseApi,
        payload?: any
    ) => {
        desktopAccess: LegacyDesktopAccessResponseApi
        payload?: any
    }
    maybeAutoSelectIntegration: () => {
        value: true
    }
    noteNewTaskDraft: () => {
        value: true
    }
    openExistingTask: (task: Task) => {
        task: Task
    }
    pickCloudTarget: (cloudTarget: string | null) => {
        cloudTarget: string | null
    }
    pickPermissionMode: (permissionMode: PermissionMode) => {
        permissionMode: PermissionMode
    }
    removeRepository: () => {
        value: true
    }
    requestRepository: () => {
        value: true
    }
    resetNewTaskData: () => {
        value: true
    }
    setActiveSuggestionGroup: (group: SuggestionGroup | null) => {
        group: SuggestionGroup | null
    }
    setCloudTargets: (
        environments: SandboxEnvironmentDTOApi[] | null,
        images: SandboxCustomImageDTOApi[] | null
    ) => {
        environments: SandboxEnvironmentDTOApi[] | null
        images: SandboxCustomImageDTOApi[] | null
    }
    setComposerFocused: (focused: boolean) => {
        focused: boolean
    }
    setDefaultRepositoryConfig: (config: PersistedRepositoryConfig) => {
        config: PersistedRepositoryConfig
    }
    setHeadlineSeed: (seed: number) => {
        seed: number
    }
    setNewTaskData: (data: Partial<TaskCreateForm>) => {
        data: Partial<TaskCreateForm>
    }
    setPersistedRepositoryConfig: (config: PersistedRepositoryConfig) => {
        config: PersistedRepositoryConfig
    }
    submitNewTask: () => {
        value: true
    }
    submitNewTaskFailure: (error: string) => {
        error: string
    }
    submitNewTaskSuccess: () => {
        value: true
    }
    toggleDefaultRepository: () => {
        value: true
    }
    toggleFavoriteCloudTarget: (cloudTarget: string) => {
        cloudTarget: string
    }
    updateActiveCreationRun: (
        runId: string,
        handoff?: RunContinuationHandoff
    ) => {
        handoff: RunContinuationHandoff | undefined
        runId: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface taskTrackerSceneLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        seedChips: (
            newTaskData: TaskCreateForm,
            dismissedKeys: Record<string, true>,
            dismissedGroups: Record<string, true>,
            chips: ContextChip[]
        ) => ContextChip[]
        startsInPlanMode: (featureFlags: FeatureFlagsSet, taskDefaults: TasksTaskDefaultsApi | null) => boolean
        autoPublishCloudRuns: (featureFlags: FeatureFlagsSet, taskDefaults: TasksTaskDefaultsApi | null) => boolean
        hasDesktopAccess: (desktopAccess: LegacyDesktopAccessResponseApi | null) => boolean
        displayHeadline: (overrideHeadlines: string[] | null, headlineSeed: number, arg: string[] | undefined) => string
        effectiveComposerOverride: (
            composerOverride: ComposerOverride | null,
            arg: ComposerOverride | undefined
        ) => ComposerOverride | null
        displayModel: (newTaskData: TaskCreateForm, defaultModel: string | null) => string
        displayEffort: (
            newTaskData: TaskCreateForm,
            defaultEffort: string | null,
            displayModel: string,
            catalogue: ModelChoiceApi[]
        ) => ReasoningEffortEnumApi
        composerAdapter: (
            newTaskData: TaskCreateForm,
            displayModel: string,
            defaultRuntimeAdapter: string | null,
            catalogue: ModelChoiceApi[]
        ) => string
        effectiveRepositoryConfig: (
            newTaskData: TaskCreateForm,
            effectiveComposerOverride: ComposerOverride | null
        ) => RepositoryConfig
        isDefaultSelection: (newTaskData: TaskCreateForm) => boolean
        startsFromDefaultRepository: (featureFlags: FeatureFlagsSet) => boolean
        isDefaultRepository: (
            newTaskData: TaskCreateForm,
            defaultRepositoryConfig: PersistedRepositoryConfig
        ) => boolean
        favoriteCloudTarget: (taskDefaults: TasksTaskDefaultsApi | null) => string | null
        cloudTargetEnabled: (
            featureFlags: FeatureFlagsSet,
            effectiveComposerOverride: ComposerOverride | null
        ) => boolean
        selectedCloudTarget: (
            cloudTargetEnabled: boolean,
            newTaskData: TaskCreateForm,
            favoriteCloudTarget: string | null,
            sandboxEnvironments: SandboxEnvironmentDTOApi[] | null,
            customImages: SandboxCustomImageDTOApi[] | null
        ) => string | null
        selectedCloudTargetIds: (selectedCloudTarget: string | null) => CloudTargetIds
    }
}

export type taskTrackerSceneLogicType = MakeLogicType<
    taskTrackerSceneLogicValues,
    taskTrackerSceneLogicActions,
    TaskTrackerSceneLogicProps,
    taskTrackerSceneLogicMeta
>

/**
 * The server refused 2.0 to a page that still shows it, such as one rendered before a flag outage.
 * Classic PostHog AI takes over for the rest of the session, with the user's message as its draft.
 */
function moveToClassicPostHogAI(featureFlags: FeatureFlagsSet, message: string, panelId: string | undefined): void {
    revokePostHogAIAccess()
    // A side panel or the AI scene swaps to classic in place, so its host takes the message. The message never
    // goes in the URL, because pageview events record the full URL.
    const swapsInPlace = !!panelId || removeProjectIdIfPresent(router.values.location.pathname) === urls.ai()
    if (message.trim()) {
        if (swapsInPlace) {
            runnerPanelLogic({ panelId }).actions.handOffToClassic(message)
        } else {
            stashPendingAiPrompt(message)
        }
    }
    // featureFlagLogic applies the revocation when it computes the flags, so resending the current flags applies it.
    // oxlint-disable-next-line react-doctor/no-json-parse-stringify-clone
    const currentFlags: Record<string, string | boolean> = JSON.parse(JSON.stringify(featureFlags))
    featureFlagLogic.findMounted()?.actions.setFeatureFlags(Object.keys(currentFlags), currentFlags)
    if (!swapsInPlace) {
        router.actions.push(urls.ai())
    }
}

export const taskTrackerSceneLogic = kea<taskTrackerSceneLogicType>([
    path(['products', 'posthog_ai', 'frontend', 'scenes', 'TaskTracker', 'taskTrackerSceneLogic']),
    props({} as TaskTrackerSceneLogicProps),
    // No `panelId` (the scene's own mount) resolves to the same 'scene' key every existing unbound
    // `useValues(taskTrackerSceneLogic)` / `taskTrackerSceneLogic.actions...` call site already relies on —
    // only an embedded caller that passes `panelId` gets its own instance.
    key((props) => props.panelId ?? 'scene'),

    connect((props: TaskTrackerSceneLogicProps) => ({
        values: [
            runnerPanelLogic(props),
            ['activeCreation', 'historyExpanded'],
            tasksLogic,
            ['tasks', 'repositories', 'taskListParams'],
            integrationsLogic,
            ['integrations', 'githubIntegrations'],
            chatContextLogic({}),
            ['pageItems', 'picks', 'chips'],
            attachedContextLogic,
            ['dismissedKeys', 'dismissedGroups'],
            aiConsentLogic,
            ['dataProcessingAccepted'],
            projectLogic,
            ['currentProjectId'],
            composerSeedLogic(props),
            ['seed'],
            composerOverrideLogic,
            ['composerOverride'],
            welcomeOverrideLogic,
            ['overrideHeadlines'],
            modelCatalogueLogic,
            ['catalogue'],
            // Only `panelId`: the scene is mounted with the `/tasks/:taskId` route param in its props, and
            // this composer always creates a fresh task, so a forwarded `taskId` would point the warm at
            // the resume endpoint for a task that doesn't exist yet.
            taskWarmLogic({ panelId: props.panelId }),
            ['warmLease'],
            composerAttachmentsLogic({ attachmentsKey: props.panelId ?? 'scene' }),
            ['stagedAttachments'],
            taskRunDefaultsLogic,
            ['defaultModel', 'defaultEffort', 'defaultRuntimeAdapter', 'defaultsResolved'],
            taskDefaultsLogic,
            ['taskDefaults', 'defaultCloudTargetSaving'],
            featureFlagLogic,
            ['featureFlags'],
        ],
        actions: [
            taskRunDefaultsLogic,
            ['loadMyConfigSuccess'],
            taskDefaultsLogic,
            ['saveDefaultCloudTarget'],
            runnerPanelLogic(props),
            ['setActiveCreation', 'clearActiveCreation', 'setStartupDraft', 'toggleHistory', 'setHistoryExpanded'],
            tasksLogic,
            ['loadTasks', 'loadRepositories', 'deleteTask'],
            integrationsLogic,
            ['loadIntegrationsSuccess'],
            attachedContextLogic,
            ['contextDelivered', 'removePickedItem', 'dismissContext'],
            toolStreamEventsLogic,
            ['claimApplyBackTargets', 'releaseApplyBackTargets'],
            composerSeedLogic(props),
            ['consumeSeed', 'setSeed'],
            taskWarmLogic({ panelId: props.panelId }),
            ['noteDraft', 'prepareSubmit', 'consumeWarm', 'releaseWarm'],
            composerAttachmentsLogic({ attachmentsKey: props.panelId ?? 'scene' }),
            ['addFiles', 'removeAttachments', 'setUploading'],
        ],
    })),

    actions({
        setNewTaskData: (data: Partial<TaskCreateForm>) => ({ data }),
        resetNewTaskData: true,
        applyDefaultPermissionMode: true,
        pickPermissionMode: (permissionMode: PermissionMode) => ({ permissionMode }),
        submitNewTask: true,
        submitNewTaskSuccess: true,
        submitNewTaskFailure: (error: string) => ({ error }),
        maybeAutoSelectIntegration: true,
        setActiveSuggestionGroup: (group: SuggestionGroup | null) => ({ group }),
        applySuggestion: (item: SuggestionItem) => ({ item }),
        applyPrefill: (prompt: string, mode?: PermissionMode) => ({ prompt, mode }),
        setHeadlineSeed: (seed: number) => ({ seed }),
        setPersistedRepositoryConfig: (config: PersistedRepositoryConfig) => ({ config }),
        setDefaultRepositoryConfig: (config: PersistedRepositoryConfig) => ({ config }),
        toggleDefaultRepository: true,
        requestRepository: true,
        removeRepository: true,
        openExistingTask: (task: Task) => ({ task }),
        // Re-points the panel at a fresh run started from the composer on a reopened terminal task
        // (the run surface's own re-pointing targets the detail scene, which the panel doesn't render).
        updateActiveCreationRun: (runId: string, handoff?: RunContinuationHandoff) => ({ runId, handoff }),
        blockOnConsent: true,
        clearConsentBlock: true,
        // Pulls any pending `composerSeedLogic` seed into the composer (prefill + optional auto-submit).
        applyComposerSeed: true,
        noteNewTaskDraft: true,
        setComposerFocused: (focused: boolean) => ({ focused }),
        pickCloudTarget: (cloudTarget: string | null) => ({ cloudTarget }),
        toggleFavoriteCloudTarget: (cloudTarget: string) => ({ cloudTarget }),
        setCloudTargets: (
            environments: SandboxEnvironmentDTOApi[] | null,
            images: SandboxCustomImageDTOApi[] | null
        ) => ({ environments, images }),
    }),

    reducers({
        composerFocused: [false, { setComposerFocused: (_, { focused }) => focused }],
        newTaskData: [
            EMPTY_TASK_FORM as TaskCreateForm,
            {
                setNewTaskData: (state, { data }) => ({
                    ...state,
                    ...data,
                    seedContextItems:
                        'seedContextItems' in data
                            ? data.seedContextItems
                            : data.description !== undefined && data.description !== state.description
                              ? undefined
                              : state.seedContextItems,
                }),
                resetNewTaskData: () => EMPTY_TASK_FORM,
                pickPermissionMode: (state, { permissionMode }) => ({ ...state, permissionMode }),
                pickCloudTarget: (state, { cloudTarget }) => ({ ...state, cloudTarget }),
                applyDefaultPermissionMode: (state) => ({
                    ...state,
                    permissionMode: InitialPermissionModeEnumApi.Plan,
                }),
            },
        ],
        permissionModePicked: [
            false,
            {
                pickPermissionMode: () => true,
                resetNewTaskData: () => false,
            },
        ],
        isSubmittingTask: [
            false,
            {
                submitNewTask: () => true,
                submitNewTaskSuccess: () => false,
                submitNewTaskFailure: () => false,
                blockOnConsent: () => false,
            },
        ],
        consentBlocked: [
            false,
            {
                blockOnConsent: () => true,
                clearConsentBlock: () => false,
                submitNewTask: () => false,
            },
        ],
        // Last repo/integration the user picked, persisted to localStorage so the composer comes back pre-filled.
        persistedRepositoryConfig: [
            {} as PersistedRepositoryConfig,
            { persist: true, storageKey: LAST_REPOSITORY_CONFIG_STORAGE_KEY },
            {
                setPersistedRepositoryConfig: (_, { config }) => config,
            },
        ],
        defaultRepositoryConfig: [
            {} as PersistedRepositoryConfig,
            { persist: true, storageKey: DEFAULT_REPOSITORY_CONFIG_STORAGE_KEY },
            {
                setDefaultRepositoryConfig: (_, { config }) => config,
            },
        ],
        sandboxEnvironments: [
            null as SandboxEnvironmentDTOApi[] | null,
            {
                setCloudTargets: (_, { environments }) => environments,
            },
        ],
        customImages: [
            null as SandboxCustomImageDTOApi[] | null,
            {
                setCloudTargets: (_, { images }) => images,
            },
        ],
        activeSuggestionGroup: [
            null as SuggestionGroup | null,
            {
                setActiveSuggestionGroup: (_, { group }) => group,
                // Clearing the description (e.g. after submit/reset) collapses any open dropdown.
                setNewTaskData: (state, { data }) =>
                    data.description !== undefined && !data.description ? null : state,
                resetNewTaskData: () => null,
            },
        ],
        headlineSeed: [
            0,
            {
                setHeadlineSeed: (_, { seed }) => seed,
            },
        ],
    }),

    loaders({
        desktopAccess: [
            null as LegacyDesktopAccessResponseApi | null,
            {
                loadDesktopAccess: async () => codeInvitesCheckAccessRetrieve(),
            },
        ],
    }),

    selectors({
        seedChips: [
            (s) => [s.newTaskData, s.dismissedKeys, s.dismissedGroups, s.chips],
            (
                newTaskData: TaskCreateForm,
                dismissedKeys: Record<string, true>,
                dismissedGroups: Record<string, true>,
                chips: ContextChip[]
            ): ContextChip[] => {
                const shown = new Set(chips.map((chip) => chip.id))
                return (newTaskData.seedContextItems ?? [])
                    .filter(
                        (item) =>
                            !item.hidden &&
                            !dismissedKeys[attachedContextItemKey(item)] &&
                            !(item.dismissGroup && dismissedGroups[item.dismissGroup])
                    )
                    .map(contextChip)
                    .filter((chip) => {
                        if (shown.has(chip.id)) {
                            return false
                        }
                        shown.add(chip.id)
                        return true
                    })
            },
        ],
        startsInPlanMode: [
            (s) => [s.featureFlags, s.taskDefaults],
            (featureFlags: FeatureFlagsSet, taskDefaults: TasksTaskDefaultsApi | null): boolean =>
                !!featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV] && !!taskDefaults?.start_in_plan_mode,
        ],
        autoPublishCloudRuns: [
            (s) => [s.featureFlags, s.taskDefaults],
            (featureFlags: FeatureFlagsSet, taskDefaults: TasksTaskDefaultsApi | null): boolean =>
                !!featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV] && !!taskDefaults?.auto_publish_cloud_runs,
        ],
        hasDesktopAccess: [
            (s) => [s.desktopAccess],
            (desktopAccess: LegacyDesktopAccessResponseApi | null): boolean => desktopAccess?.has_access ?? false,
        ],
        // Contextual headlines registered by the active scene (welcomeOverrideLogic) win over the
        // generic defaults; the seed keeps the pick stable across re-renders.
        displayHeadline: [
            (s) => [s.overrideHeadlines, s.headlineSeed, (_, p: TaskTrackerSceneLogicProps) => p.welcomeHeadlines],
            (
                overrideHeadlines: string[] | null,
                headlineSeed: number,
                welcomeHeadlines: string[] | undefined
            ): string => pickHeadline(welcomeHeadlines ?? overrideHeadlines ?? DEFAULT_HEADLINES, headlineSeed),
        ],
        effectiveComposerOverride: [
            (s) => [s.composerOverride, (_, p: TaskTrackerSceneLogicProps) => p.composerOverride],
            (
                globalOverride: ComposerOverride | null,
                localOverride: ComposerOverride | undefined
            ): ComposerOverride | null => localOverride ?? globalOverride,
        ],
    }),

    selectors({
        // The pickers render these and a submit sends exactly these, so the composer can never
        // show one model or effort while the run launches with another.
        displayModel: [
            (s) => [s.newTaskData, s.defaultModel],
            (newTaskData: TaskCreateForm, defaultModel: string | null): string =>
                newTaskData.model ?? defaultModel ?? DEFAULT_COMPOSER_MODEL,
        ],
        displayEffort: [
            (s) => [s.newTaskData, s.defaultEffort, s.displayModel, s.catalogue],
            (
                newTaskData: TaskCreateForm,
                defaultEffort: string | null,
                displayModel: string,
                catalogue: ModelChoiceApi[]
            ): ReasoningEffortEnumApi =>
                resolveEffortForModel(catalogue, newTaskData.reasoningEffort ?? defaultEffort, displayModel),
        ],
        // The harness the composer's controls speak for. An explicit pick derives it from the
        // catalogue; an untouched selection carries the server-resolved default's adapter, which
        // stays right even when a stale catalogue no longer lists the default's model.
        composerAdapter: [
            (s) => [s.newTaskData, s.displayModel, s.defaultRuntimeAdapter, s.catalogue],
            (
                newTaskData: TaskCreateForm,
                displayModel: string,
                defaultRuntimeAdapter: string | null,
                catalogue: ModelChoiceApi[]
            ): string =>
                newTaskData.model || !defaultRuntimeAdapter
                    ? getRuntimeAdapterForModel(catalogue, displayModel)
                    : defaultRuntimeAdapter,
        ],
        // The shared form may still hold a remembered repo while the picker is hidden. Drop it here, not from the form.
        effectiveRepositoryConfig: [
            (s) => [s.newTaskData, s.effectiveComposerOverride],
            (newTaskData: TaskCreateForm, composerOverride: ComposerOverride | null): RepositoryConfig =>
                composerOverride?.hideRepositorySelector ? {} : newTaskData.repositoryConfig,
        ],
        // Neither picker touched: submit omits the triple so the backend resolves it, which also
        // lets a warm run provisioned under the default match.
        isDefaultSelection: [
            (s) => [s.newTaskData],
            (newTaskData: TaskCreateForm): boolean => !newTaskData.model && !newTaskData.reasoningEffort,
        ],
        startsFromDefaultRepository: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean =>
                !!featureFlags[FEATURE_FLAGS.PHAI_QUILL] || !!featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV],
        ],
        isDefaultRepository: [
            (s) => [s.newTaskData, s.defaultRepositoryConfig],
            (newTaskData: TaskCreateForm, defaultRepositoryConfig: PersistedRepositoryConfig): boolean =>
                !!newTaskData.repositoryConfig.repository &&
                !newTaskData.repositoryConfig.repositoryIntegrationId &&
                newTaskData.repositoryConfig.repository === defaultRepositoryConfig.repository &&
                newTaskData.repositoryConfig.integrationId === defaultRepositoryConfig.integrationId,
        ],
        favoriteCloudTarget: [
            (s) => [s.taskDefaults],
            (taskDefaults: TasksTaskDefaultsApi | null): string | null => taskDefaults?.default_cloud_target ?? null,
        ],
        cloudTargetEnabled: [
            (s) => [s.featureFlags, s.effectiveComposerOverride],
            (featureFlags: FeatureFlagsSet, composerOverride: ComposerOverride | null): boolean =>
                (!!featureFlags[FEATURE_FLAGS.PHAI_QUILL] || !!featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV]) &&
                !composerOverride?.hideRepositorySelector,
        ],
        selectedCloudTarget: [
            (s) => [s.cloudTargetEnabled, s.newTaskData, s.favoriteCloudTarget, s.sandboxEnvironments, s.customImages],
            (
                cloudTargetEnabled: boolean,
                newTaskData: TaskCreateForm,
                favoriteCloudTarget: string | null,
                environments: SandboxEnvironmentDTOApi[] | null,
                images: SandboxCustomImageDTOApi[] | null
            ): string | null => {
                if (!cloudTargetEnabled) {
                    return null
                }
                const picked = newTaskData.cloudTarget !== undefined ? newTaskData.cloudTarget : favoriteCloudTarget
                return picked && !isMissingCloudTarget(picked, environments, images) ? picked : null
            },
        ],
        selectedCloudTargetIds: [
            (s) => [s.selectedCloudTarget],
            (selectedCloudTarget: string | null): CloudTargetIds => cloudTargetIds(selectedCloudTarget),
        ],
    }),

    listeners(({ actions, values, cache, props }) => ({
        // Release the manually-mounted optimistic stream once the create resolves (navigated to the real run)
        // or fails (returned to the composer), so the throwaway draft instance never leaks.
        clearActiveCreation: () => {
            cache.disposables.dispose('active-creation')
        },
        // Resetting the form (after a successful submit) wipes the repo selection; immediately re-derive it
        // (last persisted pick, else the first connected GitHub org) so the composer comes back with the
        // picker populated rather than blank.
        resetNewTaskData: () => {
            actions.maybeAutoSelectIntegration()
            if (values.startsInPlanMode) {
                actions.applyDefaultPermissionMode()
            }
        },
        removePickedItem: ({ key, taskId }) => {
            const seedItem = taskId
                ? undefined
                : values.newTaskData.seedContextItems?.find((item) => attachedContextItemKey(item) === key)
            if (seedItem) {
                actions.dismissContext(key, seedItem.dismissGroup)
            }
        },
        loadMyConfigSuccess: () => {
            if (values.startsInPlanMode && !values.permissionModePicked) {
                actions.applyDefaultPermissionMode()
            }
            actions.noteNewTaskDraft()
        },
        // Remember the repo/integration whenever the picker changes it to a real selection. Clearing the
        // repo ("No repo" option) is intentionally NOT persisted so the next visit restores the last good pick.
        setNewTaskData: ({ data }) => {
            // A host default owns this composer's starting repo, so picks made here keep the shared memory intact.
            // The memory holds GitHub repositories only, so a GitLab pick leaves the last GitHub repo in place.
            if (
                data.repositoryConfig?.repository &&
                !data.repositoryConfig.repositoryIntegrationId &&
                !props.initialRepositoryConfig
            ) {
                const { integrationId, repository } = data.repositoryConfig
                actions.setPersistedRepositoryConfig({ integrationId, repository })
            }
            // Warm a sandbox while the user is still typing, so the submit lands on one that is already
            // up. `useDebouncedDraft` already coalesces keystrokes into this action, and `taskWarmLogic`
            // debounces again before it commits to a sandbox. Skipped while a run is being created —
            // that run is the desired state, not a warm.
            // Consent gates warming as it gates submitting (see `submitNewTask`): a warm boots a cloud
            // sandbox and clones the selected repository, so it must not run before the organization
            // accepts AI data processing.
            actions.noteNewTaskDraft()
        },
        // A run on the ChatGPT plan can't use a warm sandbox, so switching the billing re-decides the warm.
        [codexBillingLogic.actionTypes.setPreferredCodexModelAccess]: () => {
            actions.noteNewTaskDraft()
        },
        toggleDefaultRepository: () => {
            const { integrationId, repository, repositoryIntegrationId } = values.newTaskData.repositoryConfig
            if (!repository || repositoryIntegrationId) {
                return
            }
            const starred = !values.isDefaultRepository
            actions.setDefaultRepositoryConfig(starred ? { integrationId, repository } : {})
            posthog.capture('task composer repository starred', { starred })
        },
        requestRepository: () => {
            posthog.capture('task composer repository requested')
        },
        removeRepository: () => {
            actions.setNewTaskData({
                repositoryConfig: {
                    ...values.newTaskData.repositoryConfig,
                    repository: undefined,
                    branch: undefined,
                    repositoryIntegrationId: undefined,
                },
            })
            posthog.capture('task composer repository removed')
        },
        pickCloudTarget: ({ cloudTarget }) => {
            posthog.capture('task composer environment picked', {
                kind: cloudTarget?.split(':')[0] ?? 'default',
            })
            actions.noteNewTaskDraft()
        },
        toggleFavoriteCloudTarget: ({ cloudTarget }) => {
            if (values.defaultCloudTargetSaving) {
                return
            }
            const next = values.favoriteCloudTarget === cloudTarget ? null : cloudTarget
            posthog.capture('task composer environment starred', { starred: next !== null })
            actions.saveDefaultCloudTarget(next, values.favoriteCloudTarget)
            actions.noteNewTaskDraft()
        },
        setCloudTargets: () => {
            actions.noteNewTaskDraft()
        },
        setComposerFocused: () => {
            actions.noteNewTaskDraft()
        },
        noteNewTaskDraft: () => {
            if (values.activeCreation || !values.dataProcessingAccepted) {
                return
            }
            if (values.effectiveRepositoryConfig.repository) {
                actions.releaseWarm()
                return
            }
            if (!values.defaultsResolved) {
                return
            }
            const request = buildWarmRequest(
                { ...values.newTaskData, repositoryConfig: values.effectiveRepositoryConfig },
                values.catalogue,
                values.displayModel,
                values.displayEffort,
                values.selectedCloudTargetIds
            )
            if (request) {
                actions.noteDraft(
                    values.newTaskData.description.trim().length > 0,
                    request,
                    !usesChatGptPlan(values.composerAdapter),
                    values.composerFocused
                )
            } else if (values.effectiveRepositoryConfig.repositoryIntegrationId) {
                // A sandbox warmed for an earlier GitHub pick can't serve a GitLab task.
                actions.releaseWarm()
            }
        },
        // Restore the remembered repo (or fall back to the first connected GitHub integration) when nothing is
        // chosen yet. The IntegrationChoice picker that used to own this selection is no longer rendered.
        maybeAutoSelectIntegration: () => {
            const selection = values.newTaskData.repositoryConfig
            if (selection.integrationId || selection.repositoryIntegrationId) {
                return
            }
            const githubIntegrations = values.githubIntegrations
            if (githubIntegrations.length === 0) {
                return
            }
            // Restore the host default or the last-used repo only if its integration is still connected. Branch
            // is left unset so GitHubBranchCombobox re-selects the repo's actual default branch.
            const initial = props.initialRepositoryConfig
            const { integrationId, repository } = initial?.repository
                ? { integrationId: initial.integrationId ?? githubIntegrations[0].id, repository: initial.repository }
                : values.startsFromDefaultRepository
                  ? values.defaultRepositoryConfig
                  : values.persistedRepositoryConfig
            if (integrationId && githubIntegrations.some((integration) => integration.id === integrationId)) {
                actions.setNewTaskData({ repositoryConfig: { integrationId, repository } })
                return
            }
            actions.setNewTaskData({
                repositoryConfig: {
                    ...values.newTaskData.repositoryConfig,
                    integrationId: githubIntegrations[0].id,
                },
            })
        },
        loadIntegrationsSuccess: () => {
            actions.maybeAutoSelectIntegration()
        },
        // Fill the composer with the suggestion; submit straight away unless it needs the user to finish
        // typing (the component focuses the textarea in that case).
        applyPrefill: ({ prompt, mode }) => {
            if (mode && getModesForRuntimeAdapter(values.composerAdapter).includes(mode)) {
                actions.pickPermissionMode(mode)
            }
            actions.applySuggestion({ content: prompt, requiresUserInput: true })
        },
        applySuggestion: ({ item }) => {
            actions.setNewTaskData({ description: item.content, seedContextItems: undefined })
            if (!item.requiresUserInput) {
                actions.submitNewTask()
            }
        },
        submitNewTask: async () => {
            if (cache.submittingTask && !cache.submittingTask.isDisposed) {
                return
            }
            if (!values.dataProcessingAccepted) {
                actions.blockOnConsent()
                return
            }

            // The backend strips `pending_user_message`, and the live echo carries that stripped text. The
            // optimistic bubble must match it exactly, or the echo renders as a second copy of the message.
            const description = values.newTaskData.description.trim()
            const handoffRequestId = takeSeedHandoffId(cache, description)
            const onTaskCreated = props.onTaskCreated
            const { permissionMode } = values.newTaskData
            const repositoryConfig = values.effectiveRepositoryConfig
            const gitlabIntegrationId = repositoryConfig.repositoryIntegrationId
            const composerAdapter = values.composerAdapter

            if (!description) {
                lemonToast.error('Description is required')
                actions.submitNewTaskFailure('Description is required')
                return
            }
            if (values.currentProjectId == null) {
                actions.submitNewTaskFailure('Project is required')
                return
            }
            const disposables = cache.disposables
            cache.submittingTask = disposables
            const projectId = String(values.currentProjectId)
            const warmSubmission: WarmSubmission = { projectId, lease: null }
            let warmConsumed = false
            actions.prepareSubmit(warmSubmission)

            // Optimistically open the thread on send: a `runStreamLogic` keyed by a client `streamKey`, seeded
            // with the typed message + provisioning indicator, rendered by the pending `RunSurface` (the
            // composable optimistic-open primitive). Hold a manual mount so the seed is in place when the pending
            // pane renders, and survives across the React swap into the detail page (which adopts the same
            // instance by binding this `streamKey`). Released by `clearActiveCreation` (failure / leaving the run).
            const streamKey = `draft-${uuid()}`
            const { dismissedKeys, dismissedGroups } = attachedContextLogic.values
            const seedContextItems = (values.newTaskData.seedContextItems ?? []).filter(
                (item) =>
                    !dismissedKeys[attachedContextItemKey(item)] &&
                    !(item.dismissGroup && dismissedGroups[item.dismissGroup])
            )
            const seededContext = chatSendItems(
                chatSendItems(values.pageItems, values.picks, props.contextItems),
                seedContextItems
            )
            actions.claimApplyBackTargets(streamKey)
            const stream = runStreamLogic({ streamKey })
            const interaction = runInteractionLogic({
                taskId: '',
                runId: '',
                streamKey,
                interactionKey: streamKey,
                currentModel: values.displayModel,
                currentEffort: values.displayEffort,
                currentMode: permissionMode,
                currentRuntimeAdapter:
                    values.isDefaultSelection && !values.defaultRuntimeAdapter ? null : values.composerAdapter,
                currentCodexModelAccess: usesChatGptPlan(composerAdapter) ? ModelAccessEnumApi.OwnSubscription : null,
                contextItems: props.contextItems,
            })
            cache.disposables.add(
                () => {
                    const cancellation = runCancellationLogic({ streamKey })
                    const unmount = cancellation.mount()
                    const unmountInteraction = interaction.mount()
                    return () => {
                        cancellation.actions.clearCancellation()
                        unmountInteraction()
                        unmount()
                    }
                },
                'active-creation',
                { pauseOnPageHidden: false }
            )
            cache.creationRoute = creationRouteKey(router.values.location.pathname, router.values.searchParams)
            actions.setActiveCreation({ streamKey, interactionKey: streamKey, handoffRequestId })
            const sending = values.stagedAttachments
            stream.actions.startOptimisticRun(
                description,
                sending.map(({ file }) => ({ name: file.name, previewId: rememberAttachmentPreview(file) }))
            )

            try {
                const codexModelAccess = await codexModelAccessForRun(async () => {
                    if (values.isDefaultSelection && !values.defaultsResolved) {
                        await taskRunDefaultsLogic.asyncActions.loadMyConfig()
                        if (!values.defaultsResolved) {
                            return null
                        }
                    }
                    return values.composerAdapter
                })
                const onChatGptPlan = codexModelAccess === ModelAccessEnumApi.OwnSubscription
                // Files can only be uploaded against something that already exists. A warm lease names a task
                // and a run, so they go onto that run and ride its activation. Without one there is nothing
                // to upload to yet, so warm reuse is given up and the files are staged on the cold task.
                const attachedFiles = sending.map(({ file }) => file)
                // A lease from an earlier GitHub pick names a sandbox the GitLab task can't use.
                const warmLease = gitlabIntegrationId ? null : warmSubmission.lease
                const suppressWarmReuse = !!gitlabIntegrationId || (attachedFiles.length > 0 && !warmLease)
                let pendingUserArtifactIds: string[] = []
                if (attachedFiles.length > 0) {
                    actions.setUploading(true)
                    if (warmLease) {
                        pendingUserArtifactIds = await uploadRunAttachments(
                            projectId,
                            warmLease.taskId,
                            warmLease.runId,
                            attachedFiles
                        )
                    }
                }

                if (values.cloudTargetEnabled && values.newTaskData.cloudTarget === undefined && !values.taskDefaults) {
                    await taskRunDefaultsLogic.asyncActions.loadMyConfig()
                    if (!values.taskDefaults) {
                        throw new CloudTargetUnresolvedError('Default environment is not resolved')
                    }
                }
                const cloudTarget = values.selectedCloudTargetIds
                const pendingUserMessage = wrapWithPosthogContext(description, seededContext)
                const autoPublish = values.autoPublishCloudRuns ? { auto_publish: true } : {}
                const runPayload = {
                    branch: repositoryConfig.branch ?? null,
                    ...cloudTarget,
                    mode: TaskExecutionModeEnumApi.Interactive,
                    pending_user_message: pendingUserMessage,
                    ...autoPublish,
                    ...(codexModelAccess ? { codex_model_access: codexModelAccess } : {}),
                }
                // An untouched selection pins nothing: the backend resolves the model triple from the
                // stored team/user default (correct even while the defaults fetch is in flight or has
                // failed) and clamps the stated permission mode to the resolved runtime. The warm run
                // was provisioned the same way, so provisioning and matching resolve alike. An explicit
                // pick sends the full displayed selection, runtime derived from the model.
                let pinnedRequest: ClaudeTaskRunCreateSchemaApi | CodexTaskRunCreateSchemaApi | null = null
                // A run on the ChatGPT plan pins the displayed Codex model, so the server can't resolve a default
                // on another harness that the plan can't pay for.
                if (!values.isDefaultSelection || onChatGptPlan) {
                    const built = buildRunCreateRequest(
                        values.catalogue,
                        values.displayModel,
                        values.displayEffort,
                        permissionMode,
                        runPayload
                    )
                    if (!('runtime_adapter' in built)) {
                        throw new Error('Run request is missing a runtime adapter')
                    }
                    pinnedRequest = built
                }
                const runRequest = pinnedRequest ?? buildServerResolvedRunCreateRequest(permissionMode, runPayload)
                const taskData: TaskCreateApi = {
                    title: '',
                    description,
                    origin_product: TaskOriginProductEnumApi.PosthogAi,
                    // PostHog AI can run without a repo; null means the task is not scoped to any repository.
                    repository: repositoryConfig.repository ?? null,
                    // The backend rejects a GitLab integration sent together with a GitHub one.
                    ...(gitlabIntegrationId
                        ? { repository_integration: gitlabIntegrationId }
                        : { github_integration: repositoryConfig.integrationId ?? null }),
                    // Warm-reuse hints. The backend matches these against an idling warm Run and, on a hit,
                    // activates it in place and returns it as `latest_run` — no second Run is created. All of
                    // them are write-only and ignored on a cold create. `branch` must be present as a key
                    // (even `null`) or reuse is never attempted at all — which is how lease-less attachments
                    // opt out. The model triple is left off when the selection is untouched, so the backend
                    // resolves it for warm matching too.
                    // A warm sandbox holds no ChatGPT token, so a run on the plan skips warm reuse and boots cold.
                    ...(suppressWarmReuse || onChatGptPlan ? {} : { branch: runPayload.branch }),
                    ...(!onChatGptPlan && warmLease?.permissionModeMutable
                        ? { warm_run_id: warmLease.runId, warm_submission_id: uuid() }
                        : {}),
                    ...(pendingUserArtifactIds.length > 0 ? { pending_user_artifact_ids: pendingUserArtifactIds } : {}),
                    ...(pinnedRequest
                        ? {
                              runtime_adapter: pinnedRequest.runtime_adapter,
                              model: pinnedRequest.model,
                              reasoning_effort: pinnedRequest.reasoning_effort,
                              initial_permission_mode: pinnedRequest.initial_permission_mode,
                          }
                        : { initial_permission_mode: permissionMode }),
                    pending_user_message: pendingUserMessage,
                    ...autoPublish,
                    ...cloudTarget,
                    ...(props.channelId ? { channel: props.channelId } : {}),
                }

                const newTask = await submitWithWarmRunRetry(
                    (options) => tasksCreate(projectId, taskData, options),
                    disposables
                )

                if (!disposables.isDisposed && values.activeCreation?.streamKey === streamKey) {
                    interaction.props.flushDraft?.()
                    interaction.actions.hydrateTaskDraft(newTask.id)
                    interaction.actions.beginTaskDraftDelivery(description)
                    interaction.actions.persistTaskDraft()
                }

                // `latest_run` set means the create matched an idling warm Run and activated it in place,
                // with `pending_user_message` as turn 1. Creating a second Run here would strand that warm
                // sandbox and cold-boot another one.
                //
                // Otherwise auto-run the task; the detail scene shows the latest run by default. The run
                // checks out the chosen branch (server falls back to the repo's default branch if unset)
                // and launches with the picked model / reasoning effort (clamped to one the model supports).
                let createdRun = newTask.latest_run
                let runId = createdRun?.id
                if (!runId) {
                    // Also covers a warm miss: reaching here after a lease upload means the create did not
                    // activate that warm run, and a cold create drops its warm hints — including the artifact
                    // ids — so the files are staged again rather than left on a run nothing will read.
                    const stagedArtifactIds =
                        attachedFiles.length > 0
                            ? await uploadStagedTaskAttachments(projectId, newTask.id, attachedFiles)
                            : []
                    const runResponse = await submitWithWarmRunRetry(
                        (options) =>
                            tasksRunCreate(
                                projectId,
                                newTask.id,
                                stagedArtifactIds.length > 0
                                    ? { ...runRequest, pending_user_artifact_ids: stagedArtifactIds }
                                    : runRequest,
                                options
                            ),
                        disposables
                    )
                    // `?? latest_run` covers the deploy skew window where this bundle outruns the backend.
                    createdRun = runResponse.run ?? runResponse.latest_run
                    runId = createdRun?.id
                }

                actions.consumeWarm(warmSubmission, runId ?? null)
                warmConsumed = true
                // Captured before the dispose check: the run started even when the user has left the composer.
                if (createdRun?.id) {
                    captureTaskRunStarted(newTask.id, createdRun)
                    capturePromptSent({
                        taskId: newTask.id,
                        isInitial: true,
                        content: description,
                        sendType: 'new',
                        files: attachedFiles,
                    })
                }

                if (disposables.isDisposed) {
                    return
                }
                if (!runId) {
                    throw new Error('Run creation did not return a run ID')
                }

                // Recording the seed under the created task stops the run's first follow-up (sent via
                // `runInteractionLogic`) from re-wrapping it, and freezes it as the chat's chips.
                actions.contextDelivered(newTask.id, seededContext, true)

                const creationIsActive = values.activeCreation?.streamKey === streamKey
                if (creationIsActive) {
                    interaction.props.flushDraft?.()
                    interaction.actions.finishTaskDraftDelivery()
                    runInteractionLogic({
                        ...interaction.props,
                        taskId: newTask.id,
                        runId,
                        currentModel: createdRun?.model ?? interaction.props.currentModel,
                        currentEffort: createdRun?.reasoning_effort ?? interaction.props.currentEffort,
                        currentMode:
                            typeof createdRun?.state?.initial_permission_mode === 'string'
                                ? createdRun.state.initial_permission_mode
                                : interaction.props.currentMode,
                        currentRuntimeAdapter: createdRun?.runtime_adapter ?? interaction.props.currentRuntimeAdapter,
                        currentCodexModelAccess:
                            typeof createdRun?.state?.codex_model_access === 'string'
                                ? createdRun.state.codex_model_access
                                : (codexModelAccess ?? interaction.props.currentCodexModelAccess),
                    })
                    // Attach the real ids to the optimistic creation so the detail page adopts this seeded stream
                    // (same `streamKey` + real `runId`) instead of cold-bootstrapping a fresh, skeleton-flashing one.
                    // Kept set across navigation; cleared by the `urlToAction` below once the user leaves this run.
                    actions.setActiveCreation({
                        streamKey,
                        taskId: newTask.id,
                        runId,
                        composerWasFocused: interaction.values.composerFocused,
                    })
                    // An embedded instance (`panelId` set) keeps the run in place because the host renders
                    // `activeCreation` instead of navigating the main app to the `/tasks/:id` detail page.
                    if (!props.panelId) {
                        router.actions.push(
                            removeProjectIdIfPresent(router.values.location.pathname) === urls.ai()
                                ? urls.aiTask(newTask.id)
                                : urls.taskDetail(newTask.id)
                        )
                    }
                } else {
                    actions.releaseApplyBackTargets(streamKey)
                }

                // Reset before signaling success: the success listener applies any seed held during this
                // submission, and resetting afterwards would wipe that seed's prefill.
                if (creationIsActive || values.newTaskData.description.trim() === description) {
                    actions.resetNewTaskData()
                }
                // Only what this send took. A failure leaves them staged, since the restored draft is resent.
                actions.removeAttachments(sending.map(({ id }) => id))
                cache.submittingTask = null
                actions.submitNewTaskSuccess()
                actions.loadTasks(values.taskListParams)
                actions.loadRepositories()
                // Every composer submits through here, so this is the one place that reaches all of them.
                todaySpacesLogic.findMounted()?.actions.loadRecentTasks()
                if (gitlabIntegrationId) {
                    posthog.capture('task composer gitlab task created')
                }
                onTaskCreated?.(newTask.id)
            } catch (error) {
                if (disposables.isDisposed) {
                    return
                }
                actions.releaseApplyBackTargets(streamKey)
                // `prepareSubmit` took the lease out of `taskWarmLogic`, so only `consumeWarm` releases it,
                // and a run that never got a message would hold a warm slot until its idle timeout.
                if (!warmConsumed) {
                    actions.consumeWarm(warmSubmission, null)
                    warmConsumed = true
                }
                if (values.activeCreation?.streamKey === streamKey) {
                    interaction.props.flushDraft?.()
                    const unsent = [
                        ...interaction.values.queuedMessages.map((message) => message.content),
                        interaction.values.composerForm.draft,
                        values.activeCreation.draft,
                    ].filter(Boolean)
                    if (unsent.length > 0) {
                        actions.setNewTaskData({
                            description: [values.newTaskData.description, ...unsent].join('\n\n'),
                            seedContextItems: values.newTaskData.seedContextItems,
                        })
                    }
                    actions.clearActiveCreation()
                }
                if (error instanceof ApiError && error.code === 'task_unavailable') {
                    moveToClassicPostHogAI(values.featureFlags, values.newTaskData.description, props.panelId)
                }
                if (error instanceof ApiError && error.code === 'warm_run_activation_unavailable') {
                    lemonToast.error("Couldn't start this run yet. Please try again.")
                }
                if (error instanceof ApiError && error.code === 'active_session_cap' && error.detail) {
                    lemonToast.error(error.detail)
                }
                if (error instanceof CloudTargetUnresolvedError) {
                    lemonToast.error("Couldn't load your default environment. Please try again.")
                }
                if (error instanceof CodexBillingUnresolvedError) {
                    lemonToast.error("Couldn't confirm your ChatGPT plan for this run. Please try again.")
                }
                cache.submittingTask = null
                actions.submitNewTaskFailure(error instanceof Error ? error.message : 'Unknown error')
            } finally {
                if (cache.submittingTask === disposables) {
                    cache.submittingTask = null
                }
                // Drops the spinners off chips that outlived a failed send.
                actions.setUploading(false)
            }
        },
        openExistingTask: ({ task }) => {
            actions.setNewTaskData({ seedContextItems: undefined })
            if (task.latest_run) {
                // No optimistic stream seeding — the run surface bootstraps the thread from the API.
                actions.setActiveCreation({ streamKey: task.latest_run.id, taskId: task.id, runId: task.latest_run.id })
                return
            }
            // Never-ran task (rare for this panel's posthog_ai origin) — fall back to the full detail page.
            // No `setActiveCreation` on this branch, so collapse history explicitly (the runnerPanelLogic
            // listener that normally does this only fires off that action).
            actions.setHistoryExpanded(false)
            router.actions.push(`/tasks/${task.id}`)
        },
        updateActiveCreationRun: ({ runId, handoff }) => {
            if (!values.activeCreation?.taskId) {
                return
            }
            actions.setActiveCreation({
                streamKey: handoff?.streamKey ?? values.activeCreation.streamKey,
                interactionKey: undefined,
                taskId: values.activeCreation.taskId,
                runId,
                draft: handoff?.draft ?? values.activeCreation.draft,
            })
        },
        // A seed arriving while this composer is already mounted (the panel was open when the host set it).
        // `setSeed` is connected from this instance's props-keyed seed logic — the bare `composerSeedLogic`
        // resolves to the default 'scene' key and would leave every embedded (panelId) instance deaf to its
        // own seeds. (A computed `composerSeedLogic(props).actionTypes.setSeed` key would work too, but the
        // call expression crashes kea-typegen once the seed logic's type file exists.)
        setSeed: () => {
            actions.applyComposerSeed()
        },
        applyComposerSeed: () => {
            const seed = values.seed
            if (!seed) {
                return
            }
            // A seed applied while a submit is in flight would start a second concurrent create/run (both
            // fighting over the composer and `activeCreation`), and the in-flight submit's success reset
            // would wipe a prefill. Leave it pending; the `submitNewTaskSuccess`/`Failure` listeners
            // re-apply it once the submission resolves, so the newest CTA still lands.
            if (values.isSubmittingTask) {
                return
            }
            // Consume-once: clear before applying so a re-entrant dispatch can't double-apply/submit.
            actions.consumeSeed()
            actions.setNewTaskData({
                description: seed.prompt,
                seedContextItems: seed.contextItems,
                ...(seed.model ? { model: seed.model, reasoningEffort: null } : {}),
            })
            cache.seedHandoff = seed.handoffRequestId ? { id: seed.handoffRequestId, prompt: seed.prompt } : undefined
            if (seed.handoffRequestId) {
                aiPromptLogic.actions.acknowledgePrompt(seed.handoffRequestId)
            }
            if (seed.files?.length) {
                actions.addFiles(seed.files)
            }
            if (seed.autoSubmit) {
                actions.submitNewTask()
            }
        },
        // Pick up a seed that was deliberately held while a submission was in flight (see `applyComposerSeed`).
        submitNewTaskSuccess: () => {
            actions.applyComposerSeed()
        },
        submitNewTaskFailure: () => {
            actions.applyComposerSeed()
        },
    })),

    events(({ actions, values }) => ({
        afterMount: () => {
            if (values.startsInPlanMode && !values.permissionModePicked) {
                actions.applyDefaultPermissionMode()
            }
            actions.loadDesktopAccess()
            actions.loadRepositories()
            // Roll a headline seed once per mount (pickHeadline forces index 0 under Storybook for
            // stable snapshots regardless of seed).
            actions.setHeadlineSeed(Math.floor(Math.random() * 1000))
            // integrationsLogic loads on its own mount (triggered by the connect above), so we don't call
            // loadIntegrations ourselves. loadIntegrationsSuccess covers that first load; this call covers
            // integrations already cached by an earlier mount.
            actions.maybeAutoSelectIntegration()
            // A host commonly seeds the composer before this logic mounts (a CTA opens the panel, then the
            // panel mounts us), so pick up any pending seed now; the `setSeed` listener covers the reverse order.
            actions.applyComposerSeed()
        },
    })),

    urlToAction(({ actions, values, props, cache }) => {
        // The optimistic creation is kept alive across the success navigation so the detail page can adopt
        // its seeded stream. Release it once the user lands anywhere other than the created task — another
        // task, the list, or back to `/tasks/new`. Before attachment, the starting page owns the creation,
        // including `/ai` when its URL prompt submits before this logic finishes mounting.
        const clearIfLeftCreatedTask = (taskId?: string): void => {
            const activeCreation = values.activeCreation
            if (
                activeCreation &&
                (activeCreation.taskId
                    ? activeCreation.taskId !== taskId
                    : creationRouteKey(router.values.location.pathname, router.values.searchParams) !==
                      cache.creationRoute)
            ) {
                actions.clearActiveCreation()
            }
        }
        // Only the list and composer fall back to classic PostHog AI. Inbox task links need no 2.0 access.
        const redirectedWithoutAccess = (taskId?: string): boolean => {
            if (props.panelId || values.featureFlags[FEATURE_FLAGS.PHAI_SANDBOX_MODE] || (taskId && taskId !== 'new')) {
                return false
            }
            router.actions.replace(urls.ai())
            return true
        }
        return {
            '/tasks': () => (redirectedWithoutAccess() ? undefined : clearIfLeftCreatedTask()),
            // An embedded instance never navigates the main app on its own creation (see `submitNewTask`), so
            // main-app URL changes are unrelated to its run — never release the side panel's active creation.
            '/tasks/:taskId': ({ taskId }) =>
                props.panelId || redirectedWithoutAccess(taskId) ? undefined : clearIfLeftCreatedTask(taskId),
            [urls.ai()]: (_, search) =>
                props.panelId
                    ? undefined
                    : clearIfLeftCreatedTask(typeof search.task === 'string' ? search.task : undefined),
            '*': () => (props.panelId ? undefined : clearIfLeftCreatedTask()),
        }
    }),
])
