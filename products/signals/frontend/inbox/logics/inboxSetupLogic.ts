import {
    MakeLogicType,
    actions,
    afterMount,
    connect,
    kea,
    listeners,
    path,
    reducers,
    selectors,
    sharedListeners,
} from 'kea'
import type { BreakPointFunction } from 'kea'
import { loaders } from 'kea-loaders'
import { combineUrl, router } from 'kea-router'
import posthog from 'posthog-js'

import { ApiError } from 'lib/api-error'
import { FEATURE_FLAGS } from 'lib/constants'
import { describeGithubSetupError, getGithubSetupErrorCode } from 'lib/integrations/githubSetupErrors'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { objectsEqual } from 'lib/utils/objects'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { visionScannersList, visionScannersPartialUpdate } from 'products/replay_vision/frontend/generated/api'

import type { FeatureFlagsSet } from '../../../../../frontend/src/lib/logic/featureFlagLogic'
import type { IntegrationType, TeamPublicType, TeamType } from '../../../../../frontend/src/types'
import type { ReplayScannerApi } from '../../../../replay_vision/frontend/generated/api.schemas'
import {
    signalsConfigCreate,
    signalsOnboardingCreate,
    signalsOnboardingList,
    signalsOnboardingCompleteCreate,
    signalsOnboardingExposeCreate,
    signalsScoutConfigCreate,
    signalsScoutConfigList,
    signalsScoutConfigUpdate,
    signalsScoutCreate,
    signalsSourceConfigsCreate,
    signalsSourceConfigsList,
    signalsSourceConfigsPartialUpdate,
} from '../../generated/api'
import type {
    FirstReportStateApi,
    InboxOnboardingDraftApi,
    InboxOnboardingStateApi,
    ScoutSuggestionItemApi,
    SelfDrivingTrialStatusApi,
    SignalScoutConfigApi,
} from '../../generated/api.schemas'
import type { InboxOnboardingStepEnumApi } from '../../generated/api.schemas'
import type { InboxOnboardingOriginEnumApi, SignalsScoutConfigSyncSurface } from '../../generated/api.schemas'
import type { AgentRosterSource } from '../components/config/agentRosterMeta'
import { captureInboxWelcomeManualSetupClicked, captureSignalSourceConnected } from '../inboxAnalytics'
import { signalSourcesLogic } from '../signalSourcesLogic'
import type { SourceProductStatus } from '../signalSourcesLogic'
import { INBOX_REPORT_SECTION_KEYS } from '../types'
import type { SignalSourceConfig } from '../types'
import {
    newInboxSetupDraft,
    reconcileInboxSetupDraft,
    selectedSourceCount,
    setupSources,
    withGuidedSetupActivationMode,
} from '../utils/inboxSetup'
import type { InboxSetupSource } from '../utils/inboxSetup'
import { inboxSetupDefaultScouts, inboxSetupScoutChoices, inboxSetupScoutLimit } from '../utils/inboxSetupScouts'
import type { InboxSetupScoutLimit } from '../utils/inboxSetupScouts'
import { quickInboxSetupDraft } from '../utils/quickInboxSetup'
import { DEFAULT_SUGGESTION_INTERVAL_MINUTES } from '../utils/scoutSuggestions'
import { reportListLogic, sectionListLogicProps } from './reportListLogic'
import { scoutFleetLogic } from './scoutFleetLogic'
import type { SignalScoutConfig } from './scoutFleetLogic'
import { scoutSuggestionsLogic } from './scoutSuggestionsLogic'
import { selfDrivingTrialLogic } from './selfDrivingTrialLogic'

// pinned: browser storage key - a rename drops the marker mid-redirect, so the return shows the button instead.
const GITHUB_CONNECT_STORAGE_KEY_PREFIX = 'inbox-quick-setup-github-connect'

function githubConnectStorageKey(teamId: number | null): string {
    return `${GITHUB_CONNECT_STORAGE_KEY_PREFIX}.${teamId ?? 'none'}`
}

// The GitHub return URL carries `onboarding_step=quick`, and anyone can send a link with it. The marker proves this
// tab left for GitHub from the Connect button, so only that return activates without another click. It is consumed
// on read, so a reload after the return shows the button instead of activating again.
function markGithubConnectStarted(teamId: number | null): void {
    try {
        window.sessionStorage.setItem(githubConnectStorageKey(teamId), '1')
    } catch {
        // Without storage the return shows an enabled Activate button, which is the safe direction to fail.
    }
}

function takeGithubConnectMarker(teamId: number | null): boolean {
    try {
        const key = githubConnectStorageKey(teamId)
        const started = window.sessionStorage.getItem(key) === '1'
        window.sessionStorage.removeItem(key)
        return started
    } catch {
        return false
    }
}

// The agent route keeps GitHub setup outside the app layout, so its activation must not move the person into the inbox.
function quickSetupRoute(): string {
    return router.values.location.pathname.endsWith(urls.inboxActivate()) ? urls.inboxActivate() : urls.inbox()
}

/** A first-report state the progress card still shows. A created report shows as a row in the report list instead. */
export interface FirstReportProgressState extends FirstReportStateApi {
    status: Exclude<FirstReportStateApi['status'], 'report_created'>
}

interface InboxSetupErrorDetails {
    http_status?: number
    error_code?: string | null
}

interface OnboardingEntry {
    teamId: number | null
    origin: InboxOnboardingOriginEnumApi
    state: InboxOnboardingStateApi
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface inboxSetupLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    githubIntegrations: IntegrationType[] // integrationsLogic
    integrations: IntegrationType[] | null // integrationsLogic
    integrationsLoading: boolean // integrationsLogic
    searchParams: Record<string, any> // router
    scoutConfigs: SignalScoutConfig[] | null // scoutFleetLogic
    scoutConfigsLoading: boolean // scoutFleetLogic
    scoutFleetSynced: boolean // scoutFleetLogic
    isRefreshing: boolean // scoutSuggestionsLogic
    suggestionSetLoading: boolean // scoutSuggestionsLogic
    suggestions: ScoutSuggestionItemApi[] // scoutSuggestionsLogic
    productDataEvents: Set<string> | null // signalSourcesLogic
    productDataEventsLoading: boolean // signalSourcesLogic
    productStatusBySource: Partial<Record<AgentRosterSource, SourceProductStatus>> // signalSourcesLogic
    scannerInventoryKnown: boolean // signalSourcesLogic
    sourceConfigs: SignalSourceConfig[] | null // signalSourcesLogic
    sourceConfigsLoading: boolean // signalSourcesLogic
    visionScanners: ReplayScannerApi[] | null // signalSourcesLogic
    visionScannersLoading: boolean // signalSourcesLogic
    currentTeam: TeamPublicType | TeamType | null // teamLogic
    currentTeamId: number | null // teamLogic
    activatesWithoutGithub: boolean
    activationDisabledReason: string | undefined
    completed: boolean
    defaultScouts: ScoutSuggestionItemApi[]
    draft: InboxOnboardingDraftApi
    editedDraft: InboxOnboardingDraftApi | null
    error: string | null
    failedOperation: 'activation' | 'other' | 'scouts' | 'sources' | null
    firstReportProgress: FirstReportProgressState | null
    githubIsOptional: boolean
    githubSkipConfirmationOpen: boolean
    githubSkipConfirmationVisible: boolean
    hasGithubIntegration: boolean
    inProgress: boolean
    isFinalStep: boolean
    isGithubOptionalSetup: boolean
    isQuickSetup: boolean
    onboardingEntry: OnboardingEntry | null
    onboardingEntryLoading: boolean
    onboardingOrigin: NonNullable<InboxOnboardingDraftApi['onboarding_origin']>
    pendingQuickActivation: 'button' | 'github_return' | 'retry' | null
    quickActivationPending: boolean
    quickSetupDraft: InboxOnboardingDraftApi | null
    quickSetupGithubReturnUrl: string
    quickSetupReady: boolean
    quickSetupSkipsGithub: boolean
    ready: boolean
    refreshingSources: boolean
    resumingSetup: boolean
    savedState: InboxOnboardingStateApi | null
    savedStateLoading: boolean
    saving: boolean
    scoutChoices: ScoutSuggestionItemApi[]
    scoutLimit: InboxSetupScoutLimit
    scoutsLoading: boolean
    shouldResumeQuickSetup: boolean
    sourceCount: number
    sources: InboxSetupSource[]
    started: boolean
    trial: SelfDrivingTrialStatusApi | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface inboxSetupLogicActions {
    loadIntegrations: (_?: any) => any // integrationsLogic
    loadScoutConfigs: (_?: void | undefined) => void // scoutFleetLogic
    materializeScoutFleet: (surface?: SignalsScoutConfigSyncSurface | undefined) => {
        surface: SignalsScoutConfigSyncSurface
    } // scoutFleetLogic
    syncScoutFleet: (_?: void | undefined) => void // scoutFleetLogic
    loadProductDataEvents: () => any // signalSourcesLogic
    loadSourceConfigs: () => any // signalSourcesLogic
    loadVisionScanners: () => any // signalSourcesLogic
    activate: (activationSource?: 'button' | 'github_return' | 'retry') => {
        activationSource: 'button' | 'github_return' | 'retry'
    }
    activateQuickSetup: (activationSource?: 'button' | 'github_return' | 'retry') => {
        activationSource: 'button' | 'github_return' | 'retry'
    }
    connectGithub: (url: string) => {
        url: string
    }
    continueFromWelcome: () => {
        value: true
    }
    expose: () => any
    exposeFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    exposeSuccess: (
        onboardingEntry: OnboardingEntry,
        payload?: any
    ) => {
        onboardingEntry: OnboardingEntry
        payload?: any
    }
    goToStep: (step: InboxOnboardingDraftApi['step']) => {
        step: InboxOnboardingStepEnumApi
    }
    loadSetup: () => any
    loadSetupFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadSetupSuccess: (
        savedState: InboxOnboardingStateApi,
        payload?: any
    ) => {
        savedState: InboxOnboardingStateApi
        payload?: any
    }
    openSetup: () => {
        value: true
    }
    patchDraft: (patch: Partial<InboxOnboardingDraftApi>) => {
        patch: Partial<InboxOnboardingDraftApi>
    }
    refreshSources: () => {
        value: true
    }
    reportInteraction: () => {
        value: true
    }
    reportStepViewed: () => {
        value: true
    }
    requestActivation: () => {
        value: true
    }
    resumeQuickSetup: () => {
        value: true
    }
    retry: () => {
        value: true
    }
    setEditedDraft: (draft: InboxOnboardingDraftApi) => {
        draft: InboxOnboardingDraftApi
    }
    setError: (
        error: string | null,
        failedOperation?: 'activation' | 'other' | 'scouts' | 'sources',
        failureReason?: 'draft_save_failed' | 'github_redirect_failed' | null,
        errorDetails?: InboxSetupErrorDetails
    ) => {
        error: string | null
        errorDetails: InboxSetupErrorDetails | undefined
        failedOperation: 'activation' | 'other' | 'scouts' | 'sources'
        failureReason: 'draft_save_failed' | 'github_redirect_failed' | null
    }
    setGithubSkipConfirmationOpen: (open: boolean) => {
        open: boolean
    }
    setPendingQuickActivation: (activationSource: 'button' | 'github_return' | 'retry' | null) => {
        activationSource: 'button' | 'github_return' | 'retry' | null
    }
    setSavedState: (state: InboxOnboardingStateApi) => {
        state: InboxOnboardingStateApi
    }
    setSaving: (saving: boolean) => {
        saving: boolean
    }
    startSetup: () => {
        value: true
    }
    syncTrialLogic: () => {
        value: true
    }
    toggleSource: (
        source: InboxSetupSource,
        enabled: boolean
    ) => {
        enabled: boolean
        source: InboxSetupSource
    }
    toggleSuggestion: (suggestion: ScoutSuggestionItemApi) => {
        suggestion: ScoutSuggestionItemApi
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface inboxSetupLogicMeta {
    sharedListeners: {
        continueQuickActivation: (
            payload: any,
            breakpoint: BreakPointFunction,
            action: {
                type: string
                payload: any
            },
            previousState: any
        ) => void | Promise<void>
    }
    __keaTypeGenInternalSelectorTypes: {
        trial: (arg: SelfDrivingTrialStatusApi | null) => SelfDrivingTrialStatusApi | null
        onboardingOrigin: (
            searchParams: Record<string, any>,
            draft: InboxOnboardingDraftApi,
            savedState: InboxOnboardingStateApi | null,
            location: {
                hash: string
                pathname: string
                search: string
            }
        ) => NonNullable<InboxOnboardingDraftApi['onboarding_origin']>
        quickSetupGithubReturnUrl: (onboardingOrigin: NonNullable<InboxOnboardingOriginEnumApi | undefined>) => string
        isGithubOptionalSetup: (savedState: InboxOnboardingStateApi | null) => boolean
        isQuickSetup: (searchParams: Record<string, any>, savedState: InboxOnboardingStateApi | null) => boolean
        quickSetupSkipsGithub: (isGithubOptionalSetup: boolean, searchParams: Record<string, any>) => boolean
        shouldResumeQuickSetup: (
            isQuickSetup: boolean,
            savedState: InboxOnboardingStateApi | null,
            hasGithubIntegration: boolean,
            searchParams: Record<string, any>,
            saving: boolean,
            error: string | null,
            completed: boolean
        ) => boolean
        quickSetupDraft: (
            sources: InboxSetupSource[],
            visionScanners: ReplayScannerApi[] | null,
            scoutConfigs: SignalScoutConfigApi[] | null,
            savedState: InboxOnboardingStateApi | null,
            featureFlags: FeatureFlagsSet,
            isGithubOptionalSetup: boolean,
            hasGithubIntegration: boolean
        ) => InboxOnboardingDraftApi | null
        quickSetupReady: (
            ready: boolean,
            quickSetupDraft: InboxOnboardingDraftApi | null,
            scoutConfigsLoading: boolean
        ) => boolean
        quickActivationPending: (
            pendingQuickActivation: 'button' | 'github_return' | 'retry' | null,
            error: string | null
        ) => boolean
        resumingSetup: (searchParams: Record<string, any>) => boolean
        sources: (
            sourceConfigs: SignalSourceConfig[] | null,
            productStatusBySource: Partial<Record<AgentRosterSource, SourceProductStatus>>,
            visionScanners: ReplayScannerApi[] | null,
            currentTeam: TeamPublicType | TeamType | null
        ) => InboxSetupSource[]
        draft: (
            editedDraft: InboxOnboardingDraftApi | null,
            savedState: InboxOnboardingStateApi | null,
            sources: InboxSetupSource[],
            visionScanners: ReplayScannerApi[] | null,
            scannerInventoryKnown: boolean,
            featureFlags: FeatureFlagsSet,
            isQuickSetup: boolean,
            githubIsOptional: boolean,
            isGithubOptionalSetup: boolean
        ) => InboxOnboardingDraftApi
        scoutsLoading: (
            scoutConfigsLoading: boolean,
            suggestionSetLoading: boolean,
            isRefreshing: boolean,
            scoutChoices: ScoutSuggestionItemApi[]
        ) => boolean
        ready: (
            savedState: InboxOnboardingStateApi | null,
            sourceConfigs: SignalSourceConfig[] | null,
            visionScanners: ReplayScannerApi[] | null,
            productDataEvents: Set<string> | null,
            integrationsLoading: boolean,
            draft: InboxOnboardingDraftApi,
            scoutsLoading: boolean
        ) => boolean
        refreshingSources: (
            sourceConfigsLoading: boolean,
            visionScannersLoading: boolean,
            productDataEventsLoading: boolean
        ) => boolean
        inProgress: (savedState: InboxOnboardingStateApi | null, started: boolean, resumingSetup: boolean) => boolean
        completed: (savedState: InboxOnboardingStateApi | null) => boolean
        firstReportProgress: (savedState: InboxOnboardingStateApi | null) => FirstReportProgressState | null
        sourceCount: (draft: InboxOnboardingDraftApi) => number
        hasGithubIntegration: (
            githubIntegrations: IntegrationType[],
            onboardingEntry: OnboardingEntry | null,
            currentTeamId: number | null
        ) => boolean
        githubIsOptional: (
            isGithubOptionalSetup: boolean,
            hasGithubIntegration: boolean,
            integrations: IntegrationType[] | null,
            integrationsLoading: boolean,
            onboardingEntry: OnboardingEntry | null,
            currentTeamId: number | null
        ) => boolean
        activatesWithoutGithub: (githubIsOptional: boolean, draft: InboxOnboardingDraftApi) => boolean
        githubSkipConfirmationVisible: (githubSkipConfirmationOpen: boolean, activatesWithoutGithub: boolean) => boolean
        isFinalStep: (draft: InboxOnboardingDraftApi) => boolean
        defaultScouts: (
            scoutConfigs: SignalScoutConfigApi[] | null,
            sources: InboxSetupSource[],
            currentTeam: TeamPublicType | TeamType | null,
            productStatusBySource: Partial<Record<AgentRosterSource, SourceProductStatus>>
        ) => ScoutSuggestionItemApi[]
        scoutChoices: (
            suggestions: ScoutSuggestionItemApi[],
            defaultScouts: ScoutSuggestionItemApi[],
            draft: InboxOnboardingDraftApi
        ) => ScoutSuggestionItemApi[]
        activationDisabledReason: (
            ready: boolean,
            draft: InboxOnboardingDraftApi,
            hasGithubIntegration: boolean,
            sourceCount: number,
            githubIsOptional: boolean
        ) => string | undefined
    }
}

export type inboxSetupLogicType = MakeLogicType<
    inboxSetupLogicValues,
    inboxSetupLogicActions,
    Record<string, any>,
    inboxSetupLogicMeta
>

function isFirstReportProgress(report: FirstReportStateApi): report is FirstReportProgressState {
    return report.status !== 'report_created'
}

export const inboxSetupLogic = kea<inboxSetupLogicType>([
    path(['products', 'signals', 'inbox', 'inboxSetupLogic']),
    connect(() => ({
        values: [
            router,
            ['searchParams'],
            teamLogic,
            ['currentTeam', 'currentTeamId'],
            featureFlagLogic,
            ['featureFlags'],
            signalSourcesLogic,
            [
                'sourceConfigs',
                'sourceConfigsLoading',
                'visionScanners',
                'visionScannersLoading',
                'scannerInventoryKnown',
                'productStatusBySource',
                'productDataEvents',
                'productDataEventsLoading',
            ],
            integrationsLogic,
            ['githubIntegrations', 'integrations', 'integrationsLoading'],
            scoutFleetLogic,
            ['scoutConfigs', 'scoutConfigsLoading', 'scoutFleetSynced'],
            scoutSuggestionsLogic,
            ['suggestions', 'suggestionSetLoading', 'isRefreshing'],
        ],
        actions: [
            signalSourcesLogic,
            ['loadSourceConfigs', 'loadVisionScanners', 'loadProductDataEvents'],
            scoutFleetLogic,
            ['loadScoutConfigs', 'materializeScoutFleet', 'syncScoutFleet'],
            integrationsLogic,
            ['loadIntegrations'],
        ],
    })),
    actions({
        continueFromWelcome: true,
        startSetup: true,
        openSetup: true,
        refreshSources: true,
        reportInteraction: true,
        reportStepViewed: true,
        patchDraft: (patch: Partial<InboxOnboardingDraftApi>) => ({ patch }),
        setEditedDraft: (draft: InboxOnboardingDraftApi) => ({ draft }),
        connectGithub: (url: string) => ({ url }),
        toggleSource: (source: InboxSetupSource, enabled: boolean) => ({ source, enabled }),
        toggleSuggestion: (suggestion: ScoutSuggestionItemApi) => ({ suggestion }),
        goToStep: (step: InboxOnboardingDraftApi['step']) => ({ step }),
        activate: (activationSource: 'button' | 'github_return' | 'retry' = 'button') => ({ activationSource }),
        requestActivation: true,
        setGithubSkipConfirmationOpen: (open: boolean) => ({ open }),
        retry: true,
        syncTrialLogic: true,
        activateQuickSetup: (activationSource: 'button' | 'github_return' | 'retry' = 'button') => ({
            activationSource,
        }),
        resumeQuickSetup: true,
        setPendingQuickActivation: (activationSource: 'button' | 'github_return' | 'retry' | null) => ({
            activationSource,
        }),
        setSaving: (saving: boolean) => ({ saving }),
        setError: (
            error: string | null,
            failedOperation: 'activation' | 'sources' | 'scouts' | 'other' = 'other',
            failureReason: 'draft_save_failed' | 'github_redirect_failed' | null = null,
            errorDetails?: InboxSetupErrorDetails
        ) => ({
            error,
            failedOperation,
            failureReason,
            errorDetails,
        }),
        setSavedState: (state: InboxOnboardingStateApi) => ({ state }),
    }),
    loaders(({ values }) => ({
        onboardingEntry: [
            null as OnboardingEntry | null,
            {
                expose: async (): Promise<OnboardingEntry> => {
                    const teamId = values.currentTeamId
                    const origin = values.onboardingOrigin
                    const state = await signalsOnboardingExposeCreate(String(teamId), {
                        onboarding_origin: origin,
                    })
                    return { teamId, origin, state }
                },
            },
        ],
        savedState: [
            null as InboxOnboardingStateApi | null,
            {
                loadSetup: async () => signalsOnboardingList(String(values.currentTeamId)),
            },
        ],
    })),
    reducers({
        onboardingEntry: { expose: () => null },
        savedState: { setSavedState: (_, { state }) => state },
        editedDraft: [
            null as InboxOnboardingDraftApi | null,
            {
                setEditedDraft: (_, { draft }) => draft,
            },
        ],
        saving: [false, { setSaving: (_, { saving }) => saving }],
        error: [
            null as string | null,
            {
                setError: (_, { error }) => error,
                loadSetupFailure: (_, { error }) => error,
                exposeFailure: (_, { error }) => error,
                expose: () => null,
            },
        ],
        failedOperation: [
            null as 'activation' | 'sources' | 'scouts' | 'other' | null,
            { setError: (_, { error, failedOperation }) => (error ? failedOperation : null) },
        ],
        started: [false, { startSetup: () => true, openSetup: () => true }],
        githubSkipConfirmationOpen: [
            false,
            {
                setGithubSkipConfirmationOpen: (_, { open }) => open,
                // The dialog covers the step, and the step is where a failure of either action shows.
                activate: () => false,
                connectGithub: () => false,
            },
        ],
        // Kept through an error so Retry resumes the queued activation; cleared once activation starts or the person switches to manual setup.
        pendingQuickActivation: [
            null as 'button' | 'github_return' | 'retry' | null,
            {
                setPendingQuickActivation: (_, { activationSource }) => activationSource,
                activate: () => null,
                openSetup: () => null,
                retry: (state) => (state ? 'retry' : state),
            },
        ],
    }),
    selectors({
        trial: [
            () => [
                (state) =>
                    selfDrivingTrialLogic
                        .findMounted({ teamId: teamLogic.selectors.currentTeamId(state) })
                        ?.selectors.trial(state) ?? null,
            ],
            (trial: SelfDrivingTrialStatusApi | null): SelfDrivingTrialStatusApi | null => trial,
        ],
        onboardingOrigin: [
            (s) => [s.searchParams, s.draft, s.savedState, router.selectors.location],
            (
                params: Record<string, any>,
                draft: InboxOnboardingDraftApi,
                state: InboxOnboardingStateApi | null,
                location: { pathname: string }
            ): NonNullable<InboxOnboardingDraftApi['onboarding_origin']> =>
                location.pathname.endsWith(urls.inboxActivate()) ||
                location.pathname.endsWith(urls.inboxActivateWithoutGithub()) ||
                ['return', 'without_github', 'complete'].includes(params.agent_setup)
                    ? 'agent'
                    : (draft.onboarding_origin ?? state?.draft?.onboarding_origin ?? 'app'),
        ],
        quickSetupGithubReturnUrl: [
            (s) => [s.onboardingOrigin],
            (origin: NonNullable<InboxOnboardingDraftApi['onboarding_origin']>): string =>
                combineUrl(urls.inbox(), {
                    onboarding_step: 'quick',
                    ...(origin === 'agent' ? { agent_setup: 'return' } : {}),
                }).url,
        ],
        isGithubOptionalSetup: [
            (s) => [s.savedState],
            (state: InboxOnboardingStateApi | null): boolean => state?.github_optional_available === true,
        ],
        isQuickSetup: [
            (s) => [s.searchParams, s.savedState],
            (params: Record<string, any>, state: InboxOnboardingStateApi | null): boolean =>
                params.onboarding_step === 'quick' ||
                (!state?.draft && !['signals', 'scouts', 'github'].includes(String(params.onboarding_step))),
        ],
        // The welcome screen asks for GitHub even in the pilot, so that a person who skips it goes through the guided
        // steps and their confirmation. The pilot link that the MCP offers to agents is the one quick path without it.
        quickSetupSkipsGithub: [
            (s) => [s.isGithubOptionalSetup, s.searchParams],
            (pilot: boolean, params: Record<string, any>): boolean => pilot && params.agent_setup === 'without_github',
        ],
        shouldResumeQuickSetup: [
            (s) => [
                s.isQuickSetup,
                s.savedState,
                s.hasGithubIntegration,
                s.searchParams,
                s.saving,
                s.error,
                s.completed,
            ],
            (
                quick: boolean,
                state: InboxOnboardingStateApi | null,
                connected: boolean,
                params: Record<string, any>,
                saving: boolean,
                error: string | null,
                completed: boolean
            ): boolean =>
                quick &&
                state !== null &&
                connected &&
                params.onboarding_step === 'quick' &&
                !saving &&
                !error &&
                !completed,
        ],
        quickSetupDraft: [
            (s) => [
                s.sources,
                s.visionScanners,
                s.scoutConfigs,
                s.savedState,
                s.featureFlags,
                s.isGithubOptionalSetup,
                s.hasGithubIntegration,
            ],
            (
                sources: InboxSetupSource[],
                scanners: ReplayScannerApi[] | null,
                configs: SignalScoutConfigApi[] | null,
                state: InboxOnboardingStateApi | null,
                flags: FeatureFlagsSet,
                pilot: boolean,
                connected: boolean
            ): InboxOnboardingDraftApi | null => {
                const quickDraft = quickInboxSetupDraft(
                    sources,
                    scanners ?? [],
                    configs ?? [],
                    state?.setup_default_skills
                )
                return quickDraft
                    ? {
                          ...quickDraft,
                          automatic_implementation: !pilot && !flags[FEATURE_FLAGS.SELF_DRIVING_UBP],
                          ...(pilot && !connected ? { activation_mode: 'github_optional' as const } : {}),
                      }
                    : null
            },
        ],
        quickSetupReady: [
            (s) => [s.ready, s.quickSetupDraft, s.scoutConfigsLoading],
            (ready: boolean, draft: InboxOnboardingDraftApi | null, loading: boolean): boolean =>
                ready && draft !== null && !loading,
        ],
        quickActivationPending: [
            (s) => [s.pendingQuickActivation, s.error],
            (pending: 'button' | 'github_return' | 'retry' | null, error: string | null): boolean =>
                pending !== null && !error,
        ],
        resumingSetup: [
            (s) => [s.searchParams],
            (params: Record<string, any>): boolean =>
                ['signals', 'scouts', 'github', 'quick'].includes(String(params.onboarding_step)),
        ],
        sources: [
            (s) => [s.sourceConfigs, s.productStatusBySource, s.visionScanners, s.currentTeam],
            (
                configs: SignalSourceConfig[] | null,
                statuses: Partial<Record<AgentRosterSource, SourceProductStatus>>,
                scanners: ReplayScannerApi[] | null,
                team: TeamPublicType | TeamType | null
            ): InboxSetupSource[] =>
                setupSources(configs ?? [], statuses, scanners?.length ?? 0, !!team?.ingested_event),
        ],
        draft: [
            (s) => [
                s.editedDraft,
                s.savedState,
                s.sources,
                s.visionScanners,
                s.scannerInventoryKnown,
                s.featureFlags,
                s.isQuickSetup,
                s.githubIsOptional,
                s.isGithubOptionalSetup,
            ],
            (
                editedDraft: InboxOnboardingDraftApi | null,
                savedState: InboxOnboardingStateApi | null,
                sources: InboxSetupSource[],
                scanners: ReplayScannerApi[] | null,
                scannerInventoryKnown: boolean,
                flags: FeatureFlagsSet,
                quick: boolean,
                githubIsOptional: boolean,
                pilot: boolean
            ): InboxOnboardingDraftApi => {
                const draft = editedDraft ?? savedState?.draft
                const current = draft
                    ? reconcileInboxSetupDraft(
                          draft,
                          sources,
                          scannerInventoryKnown ? (scanners?.map((scanner) => scanner.id) ?? null) : null
                      )
                    : newInboxSetupDraft(
                          sources,
                          (scanners ?? []).map((scanner) => scanner.id)
                      )
                const usageBasedPricing = !!flags[FEATURE_FLAGS.SELF_DRIVING_UBP]
                // Quick setup sets the activation mode when it builds its own draft.
                const reconciled = quick
                    ? current
                    : withGuidedSetupActivationMode(current, githubIsOptional, usageBasedPricing)
                return reconciled.activation_mode === 'github_optional' || (quick && pilot)
                    ? { ...reconciled, automatic_implementation: false }
                    : usageBasedPricing
                      ? reconciled
                      : { ...reconciled, automatic_implementation: true }
            },
        ],
        scoutsLoading: [
            (s) => [s.scoutConfigsLoading, s.suggestionSetLoading, s.isRefreshing, s.scoutChoices],
            (configs: boolean, suggestions: boolean, refreshing: boolean, choices: ScoutSuggestionItemApi[]): boolean =>
                configs || suggestions || (refreshing && choices.length === 0),
        ],
        ready: [
            (s) => [
                s.savedState,
                s.sourceConfigs,
                s.visionScanners,
                s.productDataEvents,
                s.integrationsLoading,
                s.draft,
                s.scoutsLoading,
            ],
            (
                state: InboxOnboardingStateApi | null,
                configs: SignalSourceConfig[] | null,
                scanners: ReplayScannerApi[] | null,
                events: Set<string> | null,
                integrationsLoading: boolean,
                draft: InboxOnboardingDraftApi,
                scoutsLoading: boolean
            ): boolean =>
                state !== null &&
                configs !== null &&
                scanners !== null &&
                events !== null &&
                !integrationsLoading &&
                (draft.step !== 'scouts' || !scoutsLoading),
        ],
        refreshingSources: [
            (s) => [s.sourceConfigsLoading, s.visionScannersLoading, s.productDataEventsLoading],
            (configs: boolean, scanners: boolean, events: boolean): boolean => configs || scanners || events,
        ],
        inProgress: [
            (s) => [s.savedState, s.started, s.resumingSetup],
            (state: InboxOnboardingStateApi | null, started: boolean, resuming: boolean): boolean =>
                !state?.completed_at && (started || !!state?.draft || resuming),
        ],
        completed: [(s) => [s.savedState], (state: InboxOnboardingStateApi | null): boolean => !!state?.completed_at],
        firstReportProgress: [
            (s) => [s.savedState],
            (state: InboxOnboardingStateApi | null): FirstReportProgressState | null =>
                state?.first_report && isFirstReportProgress(state.first_report) ? state.first_report : null,
        ],
        sourceCount: [(s) => [s.draft], (draft: InboxOnboardingDraftApi): number => selectedSourceCount(draft)],
        hasGithubIntegration: [
            (s) => [s.githubIntegrations, s.onboardingEntry, s.currentTeamId],
            (integrations: IntegrationType[], entry: OnboardingEntry | null, teamId: number | null): boolean =>
                (entry && entry.teamId === teamId ? entry.state.github_repository_access : null) ??
                integrations.some((integration) => integration.installation_status !== 'unavailable'),
        ],
        // The first integrations load must settle before this is true, because an unknown connection is not a missing one.
        githubIsOptional: [
            (s) => [
                s.isGithubOptionalSetup,
                s.hasGithubIntegration,
                s.integrations,
                s.integrationsLoading,
                s.onboardingEntry,
                s.currentTeamId,
            ],
            (
                pilot: boolean,
                connected: boolean,
                integrations: IntegrationType[] | null,
                loading: boolean,
                entry: OnboardingEntry | null,
                teamId: number | null
            ): boolean =>
                (pilot || (entry?.teamId === teamId && entry?.state.githubless_onboarding_variant === 'test')) &&
                !connected &&
                !(integrations === null && loading),
        ],
        activatesWithoutGithub: [
            (s) => [s.githubIsOptional, s.draft],
            (optional: boolean, draft: InboxOnboardingDraftApi): boolean =>
                optional && draft.activation_mode === 'github_optional',
        ],
        // A person can link an existing installation from the dialog, and then its question no longer applies.
        githubSkipConfirmationVisible: [
            (s) => [s.githubSkipConfirmationOpen, s.activatesWithoutGithub],
            (open: boolean, withoutGithub: boolean): boolean => open && withoutGithub,
        ],
        isFinalStep: [(s) => [s.draft], (draft: InboxOnboardingDraftApi): boolean => draft.step === 'github'],
        defaultScouts: [
            (s) => [s.scoutConfigs, s.sources, s.currentTeam, s.productStatusBySource],
            (
                configs: SignalScoutConfigApi[] | null,
                sources: InboxSetupSource[],
                team: TeamPublicType | TeamType | null,
                statuses: Partial<Record<AgentRosterSource, SourceProductStatus>>
            ): ScoutSuggestionItemApi[] =>
                inboxSetupDefaultScouts(configs ?? [], sources, !!team?.ingested_event, statuses),
        ],
        scoutLimit: [() => [], (): InboxSetupScoutLimit => inboxSetupScoutLimit()],
        scoutChoices: [
            (s) => [s.suggestions, s.defaultScouts, s.draft],
            (
                suggestions: ScoutSuggestionItemApi[],
                defaults: ScoutSuggestionItemApi[],
                draft: InboxOnboardingDraftApi
            ): ScoutSuggestionItemApi[] =>
                inboxSetupScoutChoices(suggestions.length ? suggestions : defaults, draft.suggestions),
        ],
        activationDisabledReason: [
            (s) => [s.ready, s.draft, s.hasGithubIntegration, s.sourceCount, s.githubIsOptional],
            (
                ready: boolean,
                draft: InboxOnboardingDraftApi,
                connected: boolean,
                sourceCount: number,
                githubIsOptional: boolean
            ): string | undefined =>
                !ready
                    ? 'Loading setup'
                    : !connected && draft.activation_mode !== 'github_optional'
                      ? githubIsOptional
                          ? 'Connect GitHub or turn off automatic implementation to continue'
                          : 'Connect GitHub to continue'
                      : !sourceCount && !draft.suggestions.length
                        ? 'Select a signal source or scout'
                        : undefined,
        ],
    }),
    sharedListeners(({ actions, values }) => ({
        // The welcome screen loads the source inventory only when activation is requested, so a click can arrive before
        // the quick draft can be built. Every load the draft depends on re-enters here when it settles, failures
        // included, because a failed refresh keeps its previous value and must not leave the click spinning.
        continueQuickActivation: () => {
            const activationSource = values.pendingQuickActivation
            if (!activationSource || values.error || values.saving || values.completed) {
                return
            }
            if (values.quickSetupReady && (values.hasGithubIntegration || values.quickSetupSkipsGithub)) {
                actions.activateQuickSetup(activationSource)
                return
            }
            if (values.ready && values.scoutFleetSynced && !values.scoutConfigsLoading && !values.quickSetupDraft) {
                actions.setError(
                    'Could not find the general scout for this project. Try again, or start manually.',
                    'scouts'
                )
            }
        },
    })),
    listeners(({ values, actions, cache, selectors, sharedListeners }) => {
        let pendingSave: Promise<void> | null = null
        let persistedDraft: InboxOnboardingDraftApi | null = null
        let requestedStep: InboxOnboardingDraftApi['step'] | undefined

        const capture = (event: string, properties: Record<string, unknown> = {}): void => {
            posthog.capture(event, {
                project_id: values.currentTeamId,
                flow_version: 'ui-first-v1',
                inbox_client: 'cloud',
                onboarding_origin: values.onboardingOrigin,
                setup_mode: values.isQuickSetup ? 'quick' : 'guided',
                self_driving_ubp: values.featureFlags[FEATURE_FLAGS.SELF_DRIVING_UBP] ?? null,
                automatic_implementation: values.isQuickSetup
                    ? (values.quickSetupDraft?.automatic_implementation ?? null)
                    : values.draft.automatic_implementation,
                implementation_priority: values.draft.implementation_priority,
                activation_mode: (values.isQuickSetup ? values.quickSetupDraft : values.draft)?.activation_mode ?? null,
                githubless_onboarding_variant: values.onboardingEntry?.state.githubless_onboarding_variant ?? null,
                github_optional_available:
                    values.isGithubOptionalSetup ||
                    values.onboardingEntry?.state.githubless_onboarding_variant === 'test',
                ...properties,
            })
        }

        const saveDraft = async (step?: InboxOnboardingDraftApi['step']): Promise<void> => {
            requestedStep = step ?? requestedStep
            if (pendingSave) {
                await pendingSave
                return saveDraft()
            }
            const save = async (): Promise<void> => {
                while (!values.completed) {
                    const step = requestedStep
                    const draft = {
                        ...values.draft,
                        onboarding_origin: values.onboardingOrigin,
                        ...(step ? { step } : {}),
                    }
                    if (!values.savedState?.draft && draft.step === 'signals') {
                        return
                    }
                    if (objectsEqual(draft, persistedDraft ?? values.savedState?.draft)) {
                        return
                    }
                    const state = await signalsOnboardingCreate(String(values.currentTeamId), draft)
                    persistedDraft = draft
                    actions.setSavedState(state)
                    actions.reportInteraction()
                    if (step) {
                        actions.setEditedDraft({ ...values.draft, step })
                        requestedStep = undefined
                    }
                }
            }
            pendingSave = save()
            try {
                await pendingSave
            } finally {
                pendingSave = null
                requestedStep = undefined
            }
        }

        return {
            syncTrialLogic: () => {
                const teamId = values.currentTeamId
                if (cache.trialTeamId === teamId) {
                    return
                }
                cache.trialTeamId = teamId
                cache.disposables.dispose('trialLogic')
                if (teamId !== null) {
                    cache.disposables.add(() => selfDrivingTrialLogic({ teamId }).mount(), 'trialLogic', {
                        pauseOnPageHidden: false,
                    })
                }
            },
            continueFromWelcome: () => {
                if (values.saving || (values.inProgress && !values.isQuickSetup)) {
                    return
                }
                captureInboxWelcomeManualSetupClicked()
                capture('self-driving onboarding welcome continued')
                actions.openSetup()
            },
            openSetup: () => {
                actions.reportInteraction()
                router.actions.push(urls.inbox(), {
                    onboarding_step: values.draft.step,
                    ...(values.onboardingOrigin === 'agent' ? { agent_setup: 'return' } : {}),
                })
            },
            startSetup: () => {
                actions.setError(null)
                actions.refreshSources()
                actions.loadIntegrations()
                cache.disposables.add(() => {
                    const refresh = (): void => {
                        if (!values.saving && !values.refreshingSources) {
                            actions.refreshSources()
                        }
                    }
                    window.addEventListener('focus', refresh)
                    return () => window.removeEventListener('focus', refresh)
                }, 'setupSourceRefresh')
                actions.loadScoutConfigs()
                actions.materializeScoutFleet('onboarding')
                if (scoutSuggestionsLogic.isMounted()) {
                    scoutSuggestionsLogic.actions.loadSuggestions()
                }
                if (!values.savedState) {
                    actions.loadSetup()
                }
            },
            refreshSources: () => {
                actions.loadSourceConfigs()
                actions.loadVisionScanners()
                actions.loadProductDataEvents()
                teamLogic.actions.loadCurrentTeam()
            },
            [signalSourcesLogic.actionTypes.enableSourceProduct]: () => {
                if (values.inProgress) {
                    actions.reportInteraction()
                }
            },
            [signalSourcesLogic.actionTypes.enableSourceProductComplete]: () => actions.refreshSources(),
            [scoutFleetLogic.actionTypes.syncScoutFleetFailure]: () => {
                if (values.started) {
                    actions.setError('Could not prepare your scouts. Try again.', 'scouts')
                }
            },
            reportInteraction: () => {
                if (values.savedState?.draft && cache.startReported !== values.currentTeamId) {
                    capture('self-driving onboarding started')
                    cache.startReported = values.currentTeamId
                }
            },
            reportStepViewed: () => {
                if (!values.ready || values.isQuickSetup || values.completed) {
                    return
                }
                const key = `${values.currentTeamId}:${values.draft.step}`
                if (cache.viewedStep !== key) {
                    capture('self-driving onboarding step viewed', {
                        step: values.draft.step,
                        implementation_toggle_shown:
                            values.draft.step === 'github' && !!values.featureFlags[FEATURE_FLAGS.SELF_DRIVING_UBP],
                        github_connected: values.hasGithubIntegration,
                        github_optional: values.githubIsOptional,
                    })
                    cache.viewedStep = key
                }
            },
            setError: ({ error, failedOperation, failureReason, errorDetails }) => {
                if (error) {
                    capture('self-driving onboarding failed', {
                        step: values.draft.step,
                        failed_operation: failedOperation,
                        failure_reason: failureReason ?? failedOperation,
                        ...(failedOperation === 'activation' ? { error_message: error, ...errorDetails } : {}),
                    })
                }
            },
            loadSetupSuccess: [
                sharedListeners.continueQuickActivation,
                ({ savedState }, _, __, previousState) => {
                    const previous = selectors.savedState(previousState)?.first_report
                    if (
                        previous &&
                        previous.status !== 'report_created' &&
                        savedState.first_report?.status === 'report_created'
                    ) {
                        // The report list does not poll, so without this the first report appears only after a page reload.
                        INBOX_REPORT_SECTION_KEYS.forEach((sectionKey) => {
                            reportListLogic.findMounted(sectionListLogicProps(sectionKey))?.actions.refresh()
                        })
                    }
                },
            ],
            loadSetupFailure: () => capture('self-driving onboarding failed', { failed_operation: 'load_setup' }),
            [signalSourcesLogic.actionTypes.loadSourceConfigsSuccess]: sharedListeners.continueQuickActivation,
            [signalSourcesLogic.actionTypes.loadVisionScannersSuccess]: sharedListeners.continueQuickActivation,
            [signalSourcesLogic.actionTypes.loadProductDataEventsSuccess]: sharedListeners.continueQuickActivation,
            [integrationsLogic.actionTypes.loadIntegrationsSuccess]: sharedListeners.continueQuickActivation,
            [integrationsLogic.actionTypes.loadIntegrationsFailure]: sharedListeners.continueQuickActivation,
            [scoutFleetLogic.actionTypes.loadScoutConfigsSuccess]: sharedListeners.continueQuickActivation,
            [scoutFleetLogic.actionTypes.loadScoutConfigsFailure]: sharedListeners.continueQuickActivation,
            [scoutFleetLogic.actionTypes.syncScoutFleetSuccess]: sharedListeners.continueQuickActivation,
            [signalSourcesLogic.actionTypes.loadSourceConfigsFailure]: () => {
                actions.setError('Could not load signal sources. Try again.', 'sources')
            },
            [signalSourcesLogic.actionTypes.loadProductDataEventsFailure]: () => {
                actions.setError('Could not check which sources are ready. Try again.', 'sources')
            },
            patchDraft: async ({ patch }, breakpoint) => {
                actions.reportInteraction()
                const previousImplementation = values.draft.automatic_implementation
                actions.setEditedDraft({ ...values.draft, ...patch })
                if (
                    patch.automatic_implementation !== undefined &&
                    patch.automatic_implementation !== previousImplementation
                ) {
                    capture('self-driving onboarding implementation changed', {
                        previous_value: previousImplementation,
                        new_value: patch.automatic_implementation,
                    })
                }
                actions.setError(null)
                await breakpoint(750)
                try {
                    await saveDraft()
                } catch {
                    actions.setError(
                        'Could not save your choices. Try again before leaving setup.',
                        'other',
                        'draft_save_failed'
                    )
                }
            },
            connectGithub: async ({ url }) => {
                if (values.saving) {
                    return
                }
                actions.reportInteraction()
                actions.setSaving(true)
                actions.setError(null)
                try {
                    await saveDraft()
                    // The guided GitHub step returns to its own step, and its marker would let a later quick link
                    // replace the choices made there.
                    if (values.isQuickSetup) {
                        markGithubConnectStarted(values.currentTeamId)
                    }
                    window.location.assign(url)
                } catch {
                    actions.setError(
                        'Could not save your choices. Try again before connecting GitHub.',
                        'other',
                        'github_redirect_failed'
                    )
                } finally {
                    actions.setSaving(false)
                }
            },
            [scoutSuggestionsLogic.actionTypes.loadSuggestionsSuccess]: ({ suggestionSet }) => {
                if (values.isQuickSetup || !values.started || cache.suggestionsChecked || !suggestionSet) {
                    return
                }
                cache.suggestionsChecked = true
                if (
                    suggestionSet.status === 'empty' &&
                    !suggestionSet.generated_at &&
                    !scoutSuggestionsLogic.values.isRefreshing
                ) {
                    scoutSuggestionsLogic.actions.requestRefresh('onboarding')
                }
            },
            toggleSource: ({ source, enabled }) => {
                actions.reportInteraction()
                const draft = values.draft
                actions.patchDraft(
                    source.definition.source === 'replay_vision'
                        ? { scanner_ids: enabled ? (values.visionScanners ?? []).map((scanner) => scanner.id) : [] }
                        : {
                              sources: [
                                  ...draft.sources.filter(
                                      (item) => item.source_product !== source.definition.sourceProduct
                                  ),
                                  ...source.sources.map((item) => ({ ...item, enabled })),
                              ],
                          }
                )
            },
            toggleSuggestion: ({ suggestion }) => {
                if (
                    values.draft.suggestions.length >= values.scoutLimit.limit &&
                    !values.draft.suggestions.some((item) => item.id === suggestion.id)
                ) {
                    return
                }
                actions.reportInteraction()
                const draft = values.draft
                actions.patchDraft({
                    suggestions: draft.suggestions.some((item) => item.id === suggestion.id)
                        ? draft.suggestions.filter((item) => item.id !== suggestion.id)
                        : [...draft.suggestions, suggestion],
                })
            },
            goToStep: async ({ step }) => {
                if (values.saving) {
                    return
                }
                actions.reportInteraction()
                const previousStep = values.draft.step
                actions.setSaving(true)
                actions.setError(null)
                try {
                    await saveDraft(step)
                    const steps: InboxOnboardingDraftApi['step'][] = ['signals', 'scouts', 'github']
                    if (steps.indexOf(step) > steps.indexOf(previousStep)) {
                        capture('self-driving onboarding step completed', {
                            step: previousStep,
                            skipped: previousStep === 'scouts' && !values.draft.suggestions.length,
                        })
                    }
                    router.actions.replace(urls.inbox(), {
                        ...router.values.searchParams,
                        onboarding_step: values.savedState?.draft ? step : undefined,
                    })
                } catch (error) {
                    actions.setError(
                        error instanceof ApiError ? error.detail : 'Could not save your choices. Try again.',
                        'other',
                        'draft_save_failed'
                    )
                } finally {
                    actions.setSaving(false)
                }
            },
            retry: () => {
                if (values.failedOperation === 'activation') {
                    actions.activate('retry')
                } else if (values.failedOperation === 'sources') {
                    actions.setError(null)
                    actions.refreshSources()
                } else if (values.failedOperation === 'scouts') {
                    actions.setError(null)
                    actions.syncScoutFleet()
                } else if (values.ready) {
                    actions.goToStep(values.draft.step)
                } else {
                    actions.startSetup()
                }
            },
            resumeQuickSetup: () => {
                const githubError = getGithubSetupErrorCode(values.searchParams)
                if (values.searchParams.agent_setup === 'return' && githubError) {
                    takeGithubConnectMarker(values.currentTeamId)
                    actions.setError(describeGithubSetupError(githubError), 'other', 'github_redirect_failed')
                    return
                }
                if (values.shouldResumeQuickSetup && takeGithubConnectMarker(values.currentTeamId)) {
                    actions.activateQuickSetup('github_return')
                }
            },
            activateQuickSetup: ({ activationSource }) => {
                if (values.saving || values.completed) {
                    return
                }
                if (!values.quickSetupReady || (!values.hasGithubIntegration && !values.quickSetupSkipsGithub)) {
                    actions.setPendingQuickActivation(activationSource)
                    // Restart every prerequisite load: one that already failed would never re-enter the continuation.
                    actions.startSetup()
                    return
                }
                router.actions.replace(quickSetupRoute(), {
                    onboarding_step: 'quick',
                    ...(values.searchParams.agent_setup === 'return' ||
                    values.searchParams.agent_setup === 'without_github'
                        ? { agent_setup: values.searchParams.agent_setup }
                        : {}),
                })
                actions.setEditedDraft(values.quickSetupDraft!)
                actions.activate(activationSource)
            },
            requestActivation: () => {
                if (values.activatesWithoutGithub) {
                    actions.setGithubSkipConfirmationOpen(true)
                    capture('self-driving onboarding github skip confirmation viewed')
                } else {
                    actions.activate()
                }
            },
            activate: async ({ activationSource }) => {
                if (values.saving || cache.activating || values.activationDisabledReason) {
                    return
                }
                actions.reportInteraction()
                capture('self-driving onboarding activation requested', {
                    activation_source: activationSource,
                    github_connected: values.hasGithubIntegration,
                })
                cache.activating = true
                actions.setSaving(true)
                actions.setError(null)
                let draft = { ...values.draft, onboarding_origin: values.onboardingOrigin }
                const projectId = String(values.currentTeamId)
                const completionParams =
                    values.searchParams.agent_setup === 'return' || values.searchParams.agent_setup === 'without_github'
                        ? { agent_setup: 'complete' }
                        : undefined
                try {
                    await saveDraft()
                    actions.setSavedState(await signalsOnboardingList(projectId))
                    if (values.completed) {
                        router.actions.replace(quickSetupRoute(), completionParams)
                        return
                    }
                    let scanners: ReplayScannerApi[] = []
                    try {
                        const response = await visionScannersList(projectId, { enabled: 'enabled', limit: 1000 })
                        scanners = response.results
                        signalSourcesLogic.actions.setScannerInventoryKnown(!response.next)
                        signalSourcesLogic.actions.loadVisionScannersSuccess(scanners)
                    } catch (error) {
                        if (
                            !(error instanceof ApiError) ||
                            (error.status !== 403 && error.status !== 404) ||
                            draft.scanner_ids.length ||
                            values.visionScanners?.length
                        ) {
                            throw error
                        }
                    }
                    draft = { ...values.draft, onboarding_origin: values.onboardingOrigin }
                    await saveDraft()
                    const currentScouts =
                        draft.suggestions.length || draft.activation_scouts?.length
                            ? await signalsScoutConfigList(projectId)
                            : []
                    const activationScouts = new Set(draft.activation_scouts ?? [])
                    const persistActivationScouts = async (): Promise<void> => {
                        draft = { ...draft, activation_scouts: [...activationScouts] }
                        actions.setEditedDraft(draft)
                        await saveDraft()
                    }
                    for (const skillName of activationScouts) {
                        if (draft.suggestions.some((suggestion) => suggestion.skill_name === skillName)) {
                            continue
                        }
                        const scout = currentScouts.find((config) => config.skill_name === skillName)
                        if (scout?.enabled) {
                            await signalsScoutConfigUpdate(projectId, scout.id, { enabled: false })
                        }
                        activationScouts.delete(skillName)
                        await persistActivationScouts()
                    }
                    // Disable the legacy default before enabling any work that could create a pull request.
                    await signalsConfigCreate(projectId, { autostart_enabled: false })
                    const currentSources = await signalsSourceConfigsList(projectId, { limit: 1000 })
                    for (const source of draft.sources) {
                        const existing = currentSources.results.find(
                            (item) =>
                                item.source_product === source.source_product && item.source_type === source.source_type
                        )
                        if (existing) {
                            await signalsSourceConfigsPartialUpdate(projectId, existing.id, { enabled: source.enabled })
                        } else if (source.enabled) {
                            await signalsSourceConfigsCreate(projectId, source)
                        }
                        if (source.enabled && !existing?.enabled) {
                            captureSignalSourceConnected({
                                sourceProduct: source.source_product,
                                sourceType: source.source_type,
                                isFirstConnection: !existing,
                                viaSetupWizard: false,
                                setupMode: values.isQuickSetup ? 'quick' : 'guided',
                            })
                        }
                    }
                    for (const scanner of scanners) {
                        const enabled = draft.scanner_ids.includes(scanner.id)
                        if (scanner.emits_signals !== enabled) {
                            await visionScannersPartialUpdate(projectId, scanner.id, { emits_signals: enabled })
                        }
                    }
                    if (values.isQuickSetup) {
                        const scoutProjectId = String(teamLogic.values.currentProjectId ?? values.currentTeamId)
                        if (scoutProjectId !== projectId) {
                            await signalsConfigCreate(scoutProjectId, { autostart_enabled: false })
                        }
                        const configs = await signalsSourceConfigsList(scoutProjectId, { limit: 1000 })
                        const source = configs.results.find(
                            (item) =>
                                item.source_product === 'signals_scout' && item.source_type === 'cross_source_issue'
                        )
                        if (source) {
                            await signalsSourceConfigsPartialUpdate(scoutProjectId, source.id, { enabled: true })
                        } else {
                            await signalsSourceConfigsCreate(scoutProjectId, {
                                source_product: 'signals_scout',
                                source_type: 'cross_source_issue',
                                enabled: true,
                            })
                        }
                        if (!source?.enabled) {
                            captureSignalSourceConnected({
                                sourceProduct: 'signals_scout',
                                sourceType: 'cross_source_issue',
                                isFirstConnection: !source,
                                viaSetupWizard: false,
                                setupMode: 'quick',
                            })
                        }
                    }
                    for (const suggestion of draft.suggestions) {
                        if (
                            !currentScouts.some(
                                (config) => config.skill_name === suggestion.skill_name && config.enabled
                            )
                        ) {
                            activationScouts.add(suggestion.skill_name)
                            await persistActivationScouts()
                        }
                        const config = {
                            enabled: true,
                            emit: true,
                            run_cron_schedule: suggestion.proposed_config.run_cron_schedule ?? null,
                            run_interval_minutes:
                                suggestion.proposed_config.run_interval_minutes ?? DEFAULT_SUGGESTION_INTERVAL_MINUTES,
                        }
                        if (suggestion.kind === 'canonical') {
                            await signalsScoutConfigCreate(projectId, { skill_name: suggestion.skill_name, ...config })
                        } else {
                            await signalsScoutCreate(projectId, {
                                name: suggestion.skill_name,
                                display_name: suggestion.title,
                                description: suggestion.description,
                                body: suggestion.draft_body,
                                config,
                            })
                        }
                    }
                    const completed = await signalsOnboardingCompleteCreate(projectId, draft)
                    actions.setSavedState(completed)
                    if (!values.isQuickSetup) {
                        capture('self-driving onboarding step completed', {
                            step: 'github',
                            skipped: completed.draft?.activation_mode === 'github_optional',
                        })
                    }
                    actions.loadSourceConfigs()
                    actions.loadVisionScanners()
                    actions.loadScoutConfigs()
                    router.actions.replace(quickSetupRoute(), completionParams)
                } catch (error) {
                    const message =
                        (error instanceof ApiError && error.detail?.trim()) ||
                        'Could not finish setup. Your choices are saved. Retry activation.'
                    const errorDetails =
                        error instanceof ApiError ? { http_status: error.status, error_code: error.code } : undefined
                    actions.setError(message, 'activation', null, errorDetails)
                    posthog.captureException(error, { operation: 'inbox_activation', ...errorDetails })
                } finally {
                    actions.setSaving(false)
                    cache.activating = false
                }
            },
            [teamLogic.actionTypes.loadCurrentTeamSuccess]: () => {
                actions.syncTrialLogic()
                if (values.currentTeamId && !values.savedState && !values.savedStateLoading) {
                    actions.loadSetup()
                }
            },
        }
    }),
    afterMount(({ actions, values, cache }) => {
        actions.syncTrialLogic()
        if (values.currentTeamId) {
            actions.loadSetup()
        }
        cache.disposables.add(() => {
            const timer = window.setInterval(() => {
                if (
                    values.completed &&
                    !values.savedStateLoading &&
                    (values.savedState?.first_report?.status === 'pending' ||
                        values.savedState?.first_report?.status === 'running')
                ) {
                    actions.loadSetup()
                }
            }, 10000)
            return () => window.clearInterval(timer)
        })
    }),
])
