import { MakeLogicType, actions, afterMount, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import type { BreakPointFunction } from 'kea'
import { loaders } from 'kea-loaders'

import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { teamLogic } from 'scenes/teamLogic'

import {
    hogFunctionsCreate,
    hogFunctionsPartialUpdate,
    hogFunctionsRetrieve,
} from 'products/cdp/frontend/generated/api'
import { signalsScoutConfigUpdate } from 'products/signals/frontend/generated/api'
import type {
    ScoutMetadataApi,
    SignalScoutConfigApi,
    SignalScoutOutputDestinationsApi,
} from 'products/signals/frontend/generated/api.schemas'
import type { PatchedSignalScoutConfigUpdateApi } from 'products/signals/frontend/generated/api.schemas'
import type { ScoutDeleteEntryPoint, ScoutSurface } from 'products/signals/frontend/inbox/inboxAnalytics'
import type { ScoutReportAction } from 'products/signals/frontend/inbox/logics/scoutDetailLogic'
import { scoutFleetLogic } from 'products/signals/frontend/inbox/logics/scoutFleetLogic'
import type { SignalScoutConfig } from 'products/signals/frontend/inbox/logics/scoutFleetLogic'
import type { SignalScoutRunSummary } from 'products/signals/frontend/inbox/types'
import {
    prettifyScoutSkillName,
    runReportActivity,
    scoutDisplayName,
} from 'products/signals/frontend/inbox/utils/scoutRunsWindow'
import type { ScoutRollup } from 'products/signals/frontend/inbox/utils/scoutRunsWindow'
import { llmSkillsNamePartialUpdate, llmSkillsNameRetrieve } from 'products/skills/frontend/generated/api'

import {
    visionScannersScoutReportsList,
    visionScannersScoutReportsRetrieve,
    visionScannersScoutsCreate,
    visionScannersScoutsTemplatesList,
} from '../generated/api'
import type { ScannerScoutTemplateApi, ScoutReportApi } from '../generated/api.schemas'
import type { ScoutTemplateKeyEnumApi } from '../generated/api.schemas'
import type { ScannerScoutTemplateKey } from './scannerScout'
import { isScannerScoutConfig, isTemplateScout, scannerScoutCreatePayload, scoutSkillName } from './scannerScout'
import { isScoutDestination, scoutWebhookDestinationPayload } from './scannerScoutDelivery'

/** Everything the scout form edits, in both create and settings mode. */
export interface ScannerScoutForm {
    name: string
    body: string
    cron: string
    /** Slack rides on the scout config: the platform posts each report it files. */
    outputDestinations: SignalScoutOutputDestinationsApi
    /** Empty means no webhook; the CDP destination is created, updated, or removed to match. */
    webhookUrl: string
}

/** Where a scout's digests are delivered, read back off its CDP destinations. `skillName` is what
 * the form checks before seeding: a failed load leaves the previous scout's value in place, and
 * without it that value would be seeded into, and then saved onto, a different scout. */
export interface ScoutDelivery {
    skillName: string
    webhook: { id: string; url: string } | null
}

/** One scout's instructions, tagged with the scout they belong to for the same reason. */
export interface ScoutPrompt {
    skillName: string
    body: string
    /** The version the body was read at. The skills API needs it as `base_version` to publish an edit. */
    latestVersion: number
}

function inputValue(inputs: unknown, key: string): unknown {
    return (inputs as Record<string, { value?: unknown }> | undefined)?.[key]?.value
}

/** The destination carrying this scout's digests, read from the id its config records in
 * `output_destinations.webhook`. */
async function findScoutDelivery(
    projectId: string,
    skillName: string,
    outputDestinations: SignalScoutOutputDestinationsApi | null | undefined
): Promise<Omit<ScoutDelivery, 'skillName'>> {
    const webhookId = outputDestinations?.webhook?.hog_function_id
    if (!webhookId) {
        return { webhook: null }
    }
    // The destination is fetched by the id the config records, so this costs one request whatever
    // else the project holds. It also can't adopt someone else's destination by resemblance.
    try {
        const webhook = await hogFunctionsRetrieve(projectId, webhookId)
        // The id alone is not proof this destination is ours: `output_destinations` is caller-
        // writable, so a config can name any destination in the project, and acting on it would use
        // this reader's permissions to overwrite or delete someone else's.
        if (webhook.deleted || !isScoutDestination(webhook, skillName)) {
            return { webhook: null }
        }
        return { webhook: { id: webhookId, url: String(inputValue(webhook.inputs, 'url') ?? '') } }
    } catch (error: any) {
        if (error?.status === 404) {
            // Deleted in Data pipelines. Treat it as absent so the next save provisions a new one.
            return { webhook: null }
        }
        throw error
    }
}

export interface ScannerScoutLogicProps {
    scannerId: string
    scannerName: string
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerScoutLogicValues {
    deletingScoutIds: string[] // scoutFleetLogic
    manualRunScoutIds: string[] // scoutFleetLogic
    rollups: Map<string, ScoutRollup> // scoutFleetLogic
    scoutBannerMessage: string | null // scoutFleetLogic
    scoutConfigs: SignalScoutConfig[] | null // scoutFleetLogic
    scoutConfigsLoading: boolean // scoutFleetLogic
    scoutMetadata: ScoutMetadataApi | null // scoutFleetLogic
    updatingScoutIds: string[] // scoutFleetLogic
    createTemplateKey: ScannerScoutTemplateKey | null
    creating: boolean
    enrolled: boolean | null
    expandedSkillNames: string[]
    latestReportRow: ScoutReportApi | null
    latestRun: SignalScoutRunSummary | null
    openReportId: string | null
    openedReport: ScoutReportApi | null
    openedReportLoading: boolean
    reportsBySkill: Map<string, ScoutReportApi[]>
    rootCauseScout: SignalScoutConfigApi | null
    runningRun: SignalScoutRunSummary | null
    scoutConfigsFailed: boolean
    scoutConfigsForScanner: SignalScoutConfigApi[]
    scoutDelivery: ScoutDelivery | null
    scoutDeliveryLoading: boolean
    scoutReports: ScoutReportApi[]
    scoutReportsFailed: boolean
    scoutReportsLoading: boolean
    scoutTemplates: ScannerScoutTemplateApi[]
    scoutTemplatesFailed: boolean
    scoutTemplatesLoading: boolean
    settingsFormId: number
    settingsSaving: boolean
    settingsSkillName: string | null
    skillPrompt: ScoutPrompt | null
    skillPromptLoading: boolean
    touchedReports: {
        action: ScoutReportAction
        id: string
        touchedAt: string
    }[]
    touchedReportsKey: string
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerScoutLogicActions {
    deleteScout: (
        configId: string,
        surface?: ScoutSurface | undefined,
        entryPoint?: ScoutDeleteEntryPoint | null | undefined
    ) => {
        configId: string
        entryPoint: ScoutDeleteEntryPoint | null
        surface: ScoutSurface
    } // scoutFleetLogic
    loadScoutConfigs: (_?: void | undefined) => void // scoutFleetLogic
    loadScoutMetadata: () => any // scoutFleetLogic
    loadScoutRuns: (_?: void | undefined) => void // scoutFleetLogic
    patchScoutConfigLocally: (
        configId: string,
        updates: Partial<SignalScoutConfigApi> | PatchedSignalScoutConfigUpdateApi
    ) => {
        configId: string
        updates: Partial<SignalScoutConfigApi> | PatchedSignalScoutConfigUpdateApi
    } // scoutFleetLogic
    runScoutNow: (
        configId: string,
        note?: string | undefined
    ) => {
        configId: string
        note: string | undefined
    } // scoutFleetLogic
    updateScoutConfig: (
        configId: string,
        updates: PatchedSignalScoutConfigUpdateApi
    ) => {
        configId: string
        updates: PatchedSignalScoutConfigUpdateApi
    } // scoutFleetLogic
    closeCreateModal: () => {
        value: true
    }
    closeReport: () => {
        value: true
    }
    closeReportFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    closeReportSuccess: (
        openedReport: null,
        payload?: {
            value: true
        }
    ) => {
        openedReport: null
        payload?: {
            value: true
        }
    }
    closeScoutSettings: () => {
        value: true
    }
    createScout: (form: ScannerScoutForm) => {
        form: ScannerScoutForm
    }
    createScoutFinished: () => {
        value: true
    }
    loadOpenedReport: (_: void) => void
    loadOpenedReportFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadOpenedReportSuccess: (
        openedReport: ScoutReportApi | null,
        payload?: void
    ) => {
        openedReport: ScoutReportApi | null
        payload?: void
    }
    loadScoutDelivery: (_: void) => void
    loadScoutDeliveryFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScoutDeliverySuccess: (
        scoutDelivery: {
            skillName: string
            webhook: {
                id: string
                url: string
            } | null
        } | null,
        payload?: void
    ) => {
        scoutDelivery: {
            skillName: string
            webhook: {
                id: string
                url: string
            } | null
        } | null
        payload?: void
    }
    loadScoutReports: () => any
    loadScoutReportsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScoutReportsSuccess: (
        scoutReports: ScoutReportApi[],
        payload?: any
    ) => {
        scoutReports: ScoutReportApi[]
        payload?: any
    }
    loadScoutTemplates: () => any
    loadScoutTemplatesFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadScoutTemplatesSuccess: (
        scoutTemplates: ScannerScoutTemplateApi[],
        payload?: any
    ) => {
        scoutTemplates: ScannerScoutTemplateApi[]
        payload?: any
    }
    loadSkillPrompt: (_: void) => void
    loadSkillPromptFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadSkillPromptSuccess: (
        skillPrompt: {
            body: string
            latestVersion: number
            skillName: string
        } | null,
        payload?: void
    ) => {
        skillPrompt: {
            body: string
            latestVersion: number
            skillName: string
        } | null
        payload?: void
    }
    openCreateModal: (templateKey: ScannerScoutTemplateKey) => {
        templateKey: ScoutTemplateKeyEnumApi
    }
    openReport: (reportId: string) => {
        reportId: string
    }
    openScoutSettings: (skillName: string) => {
        skillName: string
    }
    saveScoutSettings: (form: ScannerScoutForm) => {
        form: ScannerScoutForm
    }
    saveScoutSettingsFinished: () => {
        value: true
    }
    setScoutConfigsFailed: (failed: boolean) => {
        failed: boolean
    }
    toggleScoutExpanded: (skillName: string) => {
        skillName: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerScoutLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        scoutConfigsForScanner: (scoutConfigs: SignalScoutConfigApi[] | null, arg: any) => SignalScoutConfigApi[]
        touchedReports: (
            rollups: Map<string, ScoutRollup>,
            scoutConfigsForScanner: SignalScoutConfigApi[]
        ) => {
            action: ScoutReportAction
            id: string
            touchedAt: string
        }[]
        touchedReportsKey: (
            touchedReports: {
                action: ScoutReportAction
                id: string
                touchedAt: string
            }[]
        ) => string
        latestReportRow: (scoutReports: ScoutReportApi[]) => ScoutReportApi | null
        reportsBySkill: (scoutReports: ScoutReportApi[]) => Map<string, ScoutReportApi[]>
        rootCauseScout: (scoutConfigsForScanner: SignalScoutConfigApi[]) => SignalScoutConfigApi | null
        latestRun: (
            rollups: Map<string, ScoutRollup>,
            scoutConfigsForScanner: SignalScoutConfigApi[]
        ) => SignalScoutRunSummary | null
        runningRun: (
            rollups: Map<string, ScoutRollup>,
            scoutConfigsForScanner: SignalScoutConfigApi[]
        ) => SignalScoutRunSummary | null
        enrolled: (scoutMetadata: ScoutMetadataApi | null) => boolean | null
    }
}

export type scannerScoutLogicType = MakeLogicType<
    scannerScoutLogicValues,
    scannerScoutLogicActions,
    ScannerScoutLogicProps,
    scannerScoutLogicMeta
>

/**
 * One scanner's scouts: resolves the scouts recorded as belonging to this scanner, creates
 * new ones through the review modal, and aggregates their runs and the reports they filed. Per-scout
 * management (enable, schedule, Slack, delete, run now) goes through the shared `scoutFleetLogic`.
 */
export const scannerScoutLogic = kea<scannerScoutLogicType>([
    path(['products', 'replay_vision', 'frontend', 'replay_scanners', 'scannerScoutLogic']),
    props({} as ScannerScoutLogicProps),
    key((props) => props.scannerId),

    connect(() => ({
        values: [
            scoutFleetLogic,
            [
                'scoutConfigs',
                'scoutConfigsLoading',
                'rollups',
                'scoutMetadata',
                'scoutBannerMessage',
                'updatingScoutIds',
                'manualRunScoutIds',
                'deletingScoutIds',
            ],
        ],
        actions: [
            scoutFleetLogic,
            [
                'loadScoutConfigs',
                'patchScoutConfigLocally',
                'updateScoutConfig',
                'loadScoutRuns',
                'loadScoutMetadata',
                // The fleet owns running and deleting a scout, including the double-submit guard,
                // the skill archive, and the scout analytics.
                'runScoutNow',
                'deleteScout',
            ],
        ],
    })),

    actions({
        setScoutConfigsFailed: (failed: boolean) => ({ failed }),
        toggleScoutExpanded: (skillName: string) => ({ skillName }),
        openReport: (reportId: string) => ({ reportId }),
        closeReport: true,
        openCreateModal: (templateKey: ScannerScoutTemplateKey) => ({ templateKey }),
        closeCreateModal: true,
        createScout: (form: ScannerScoutForm) => ({ form }),
        createScoutFinished: true,
        openScoutSettings: (skillName: string) => ({ skillName }),
        closeScoutSettings: true,
        saveScoutSettings: (form: ScannerScoutForm) => ({ form }),
        saveScoutSettingsFinished: true,
    }),

    loaders(({ props, values }) => ({
        // Rendered by the backend, which also keeps scouts made from them on the latest template text.
        scoutTemplates: [
            [] as ScannerScoutTemplateApi[],
            {
                loadScoutTemplates: async () => {
                    const projectId = teamLogic.values.currentProjectId
                    return projectId ? await visionScannersScoutsTemplatesList(String(projectId), props.scannerId) : []
                },
            },
        ],
        skillPrompt: [
            null as ScoutPrompt | null,
            {
                loadSkillPrompt: async (_: void, breakpoint: BreakPointFunction) => {
                    const projectId = teamLogic.values.currentProjectId
                    const skillName = values.settingsSkillName
                    if (!projectId || !skillName) {
                        return null
                    }
                    const skill = await llmSkillsNameRetrieve(String(projectId), skillName)
                    // Drop a read the user has already moved on from. Without this a slow read for
                    // one scout can land after a fast read for the next and leave that scout's body
                    // and version under the open form.
                    breakpoint()
                    // A fetch that sends no paging params caps the body at one page and reports the
                    // rest through body_next_offset. The form seeds from this value and a save
                    // replaces the whole body, so seeding a capped read would publish over every
                    // instruction past the first page. Read the rest in one request, pinned to the
                    // version the first response came from so a publish landing in between cannot
                    // splice two bodies together.
                    const full =
                        skill.body_next_offset === null
                            ? skill
                            : await llmSkillsNameRetrieve(String(projectId), skillName, {
                                  body_offset: 0,
                                  body_length: skill.body_total_length,
                                  version: skill.version,
                              })
                    breakpoint()
                    const body = full.body ?? ''
                    if (body.length < full.body_total_length) {
                        // Fail the load instead of handing the form a short body. The modal blocks
                        // saving on a failed load, so this costs the user an edit; seeding what
                        // arrived would delete the instructions that did not.
                        throw new Error('The scout instructions did not load in full.')
                    }
                    // latest_version comes from the first response, so it is the version this body
                    // was read at even if another publish landed while the rest was in flight.
                    return { skillName, body, latestVersion: skill.latest_version }
                },
            },
        ],
        // Where this scout's digests currently go. Loaded with the settings form so the delivery
        // fields show what's already set up.
        scoutDelivery: [
            null as ScoutDelivery | null,
            {
                loadScoutDelivery: async (_: void, breakpoint: BreakPointFunction) => {
                    const projectId = teamLogic.values.currentProjectId
                    const skillName = values.settingsSkillName
                    if (!projectId || !skillName) {
                        return null
                    }
                    const config = values.scoutConfigsForScanner.find((candidate) => candidate.skill_name === skillName)
                    const delivery = await findScoutDelivery(String(projectId), skillName, config?.output_destinations)
                    // The form waits for the delivery of the scout it shows, so a slower read for the previous scout must not land last.
                    breakpoint()
                    return { skillName, ...delivery }
                },
            },
        ],
        // The report the modal is showing.
        openedReport: [
            null as ScoutReportApi | null,
            {
                closeReport: () => null,
                loadOpenedReport: async (_: void, breakpoint: BreakPointFunction) => {
                    const projectId = teamLogic.values.currentProjectId
                    const reportId = values.openReportId
                    if (!projectId || !reportId) {
                        return null
                    }
                    // The list already carries the whole report, so the common path needs no request.
                    const known = values.scoutReports.find((report) => report.report_id === reportId)
                    if (known) {
                        return known
                    }
                    // Scanner-scoped on purpose: the project-wide report endpoint cannot tell which
                    // scanner produced a report, so it would serve one from a scanner the user
                    // has no access to.
                    const report = await visionScannersScoutReportsRetrieve(
                        String(projectId),
                        props.scannerId,
                        reportId
                    )
                    breakpoint()
                    return report
                },
            },
        ],
        // Every report this scanner's scouts filed, in one request through the scanner-scoped route.
        scoutReports: [
            [] as ScoutReportApi[],
            {
                loadScoutReports: async () => {
                    const projectId = teamLogic.values.currentProjectId
                    if (!projectId) {
                        return []
                    }
                    // One request through the scanner-scoped route, which is also the only path that
                    // checks the caller may read this scanner's reports. Fetching them individually
                    // from the project-wide report endpoint skipped that check.
                    return await visionScannersScoutReportsList(String(projectId), props.scannerId)
                },
            },
        ],
    })),

    reducers({
        scoutTemplatesFailed: [
            false,
            {
                loadScoutTemplates: () => false,
                loadScoutTemplatesFailure: () => true,
            },
        ],
        // The roster must not read a failed load as "no scouts yet", which is the same empty list.
        scoutConfigsFailed: [
            false,
            {
                setScoutConfigsFailed: (_, { failed }) => failed,
            },
        ],
        // A failed load leaves `scoutReports` empty, which is the same shape as a scout that has
        // filed nothing. Reading one as the other offers Run now for reports that may already
        // exist, and that click spends credits.
        scoutReportsFailed: [
            false,
            {
                loadScoutReports: () => false,
                loadScoutReportsSuccess: () => false,
                loadScoutReportsFailure: () => true,
            },
        ],
        // Which report the reader opened, if any.
        openReportId: [
            null as string | null,
            {
                openReport: (_, { reportId }) => reportId,
                closeReport: () => null,
            },
        ],
        // Which scouts have their report list open. Any number can be open at once.
        expandedSkillNames: [
            [] as string[],
            {
                toggleScoutExpanded: (state, { skillName }) =>
                    state.includes(skillName) ? state.filter((name) => name !== skillName) : [...state, skillName],
            },
        ],
        creating: [
            false,
            {
                createScout: () => true,
                createScoutFinished: () => false,
            },
        ],
        // Which template the create form is seeded from; null when the form is closed.
        createTemplateKey: [
            null as ScannerScoutTemplateKey | null,
            {
                openCreateModal: (_, { templateKey }) => templateKey,
                closeCreateModal: () => null,
                createScoutFinished: () => null,
            },
        ],
        // Which scout the settings modal is showing; null when closed.
        settingsSkillName: [
            null as string | null,
            {
                openScoutSettings: (_, { skillName }) => skillName,
                closeScoutSettings: () => null,
            },
        ],
        // Identifies the settings form on screen. The scout name cannot, because the user can
        // close the form and open the same scout again while a save is still in flight. Both the
        // open and the close move the count on, so no later form can carry an earlier form's id.
        settingsFormId: [
            0,
            {
                openScoutSettings: (state) => state + 1,
                closeScoutSettings: (state) => state + 1,
            },
        ],
        settingsSaving: [
            false,
            {
                saveScoutSettings: () => true,
                saveScoutSettingsFinished: () => false,
            },
        ],
    }),

    selectors({
        // This scanner's scouts, oldest first so the first one created stays the anchor.
        scoutConfigsForScanner: [
            (s) => [s.scoutConfigs, (_, p) => p.scannerId],
            (scoutConfigs: SignalScoutConfigApi[] | null, scannerId: string): SignalScoutConfigApi[] =>
                (scoutConfigs ?? [])
                    .filter((config) => isScannerScoutConfig(config, scannerId))
                    .sort((a, b) => (a.created_at ?? '').localeCompare(b.created_at ?? '')),
        ],
        // Only a change signal now: when the set of reports the scanner's scouts have touched
        // changes, the report list is refetched. The reports themselves come from the endpoint.
        touchedReports: [
            (s) => [s.rollups, s.scoutConfigsForScanner],
            (
                rollups: Map<string, ScoutRollup>,
                scoutConfigsForScanner: SignalScoutConfigApi[]
            ): { id: string; action: ScoutReportAction; touchedAt: string }[] => {
                const byId = new Map<string, { action: ScoutReportAction; touchedAt: string }>()
                const record = (id: string, action: ScoutReportAction, touchedAt: string): void => {
                    const existing = byId.get(id)
                    byId.set(id, {
                        action: existing?.action === 'authored' ? 'authored' : action,
                        // Recency is the latest run that touched the report, so a re-edit lifts it.
                        touchedAt: existing && existing.touchedAt > touchedAt ? existing.touchedAt : touchedAt,
                    })
                }
                for (const config of scoutConfigsForScanner) {
                    for (const run of rollups.get(config.skill_name)?.runs ?? []) {
                        const touchedAt = run.completed_at ?? run.created_at ?? run.started_at ?? ''
                        const { authored, edited } = runReportActivity(run)
                        for (const id of edited) {
                            record(id, 'edited', touchedAt)
                        }
                        for (const id of authored) {
                            record(id, 'authored', touchedAt)
                        }
                    }
                }
                return [...byId.entries()]
                    .map(([id, { action, touchedAt }]) => ({ id, action, touchedAt }))
                    .sort((a, b) => b.touchedAt.localeCompare(a.touchedAt))
            },
        ],
        // Stable key over the touched set so reports refetch only when it actually changes, not on
        // every runs-window poll.
        touchedReportsKey: [
            (s) => [s.touchedReports],
            (touchedReports: { id: string; action: ScoutReportAction }[]): string =>
                touchedReports
                    .map(({ id, action }) => `${id}:${action}`)
                    .sort()
                    .join(','),
        ],
        latestReportRow: [
            (s) => [s.scoutReports],
            // The endpoint returns them newest first.
            (scoutReports: ScoutReportApi[]): ScoutReportApi | null => scoutReports[0] ?? null,
        ],
        // The reports each scout filed, for its row in the roster.
        reportsBySkill: [
            (s) => [s.scoutReports],
            (scoutReports: ScoutReportApi[]): Map<string, ScoutReportApi[]> => {
                const bySkill = new Map<string, ScoutReportApi[]>()
                for (const report of scoutReports) {
                    bySkill.set(report.skill_name, [...(bySkill.get(report.skill_name) ?? []), report])
                }
                return bySkill
            },
        ],
        // The scanner's root cause scout, if any. While one exists the prompts stop offering another.
        rootCauseScout: [
            (s) => [s.scoutConfigsForScanner],
            (scoutConfigsForScanner: SignalScoutConfigApi[]): SignalScoutConfigApi | null =>
                scoutConfigsForScanner.find((config) => isTemplateScout(config.skill_name, 'root-cause')) ?? null,
        ],
        // Newest run across all of the scanner's scouts, for the quiet-day "last checked" line.
        latestRun: [
            (s) => [s.rollups, s.scoutConfigsForScanner],
            (
                rollups: Map<string, ScoutRollup>,
                scoutConfigsForScanner: SignalScoutConfigApi[]
            ): SignalScoutRunSummary | null =>
                scoutConfigsForScanner
                    .map((config) => rollups.get(config.skill_name)?.latestRun ?? null)
                    .filter((run): run is SignalScoutRunSummary => run !== null)
                    .sort((a, b) => (b.created_at ?? '').localeCompare(a.created_at ?? ''))[0] ?? null,
        ],
        runningRun: [
            (s) => [s.rollups, s.scoutConfigsForScanner],
            (
                rollups: Map<string, ScoutRollup>,
                scoutConfigsForScanner: SignalScoutConfigApi[]
            ): SignalScoutRunSummary | null =>
                scoutConfigsForScanner
                    .map((config) => rollups.get(config.skill_name)?.runningRun ?? null)
                    .find(Boolean) ?? null,
        ],
        // null while the metadata fetch hasn't resolved, so the UI can hold back the
        // "scouts aren't enabled" warning instead of flashing it on load.
        enrolled: [
            (s) => [s.scoutMetadata],
            (scoutMetadata: ScoutMetadataApi | null): boolean | null => scoutMetadata?.enrolled ?? null,
        ],
    }),

    listeners(({ actions, cache, props, values }) => {
        /** Brings the scout's CDP destinations in line with the form: created, repointed, or removed,
         * per channel. Best-effort by design — the scout itself is already saved, so a CDP hiccup must
         * not read as the whole save failing. */
        const reconcileDelivery = async (
            config: Pick<SignalScoutConfigApi, 'id' | 'skill_name' | 'output_destinations'>,
            form: Pick<ScannerScoutForm, 'name' | 'webhookUrl' | 'outputDestinations'>
        ): Promise<boolean> => {
            const projectId = teamLogic.values.currentProjectId
            const teamId = teamLogic.values.currentTeamId
            if (!projectId || !teamId) {
                return false
            }
            const skillName = config.skill_name
            const label = form.name.trim() || prettifyScoutSkillName(skillName)
            const url = form.webhookUrl.trim()
            try {
                const existing = await findScoutDelivery(
                    String(projectId),
                    config.skill_name,
                    config.output_destinations
                )
                const payload = url ? scoutWebhookDestinationPayload(skillName, label, url) : null
                const current = existing.webhook
                let boundId: string | null = current?.id ?? null
                if (!payload) {
                    if (current) {
                        // The hog function API forbids DELETE (ForbidDestroyModel), so removing the
                        // webhook soft-deletes it. A hard delete would fail and leave it delivering.
                        await hogFunctionsPartialUpdate(String(projectId), current.id, {
                            enabled: false,
                            deleted: true,
                        })
                    }
                    boundId = null
                } else if (current) {
                    await hogFunctionsPartialUpdate(String(projectId), current.id, payload)
                } else {
                    boundId = (await hogFunctionsCreate(String(projectId), payload)).id
                }
                // Merge onto the caller's own copy: the same save writes Slack from the form, and
                // spreading the pre-save config here would revert that edit.
                const saved = form.outputDestinations ?? config.output_destinations ?? {}
                const destinations: SignalScoutOutputDestinationsApi = {
                    ...saved,
                    webhook: boundId ? { hog_function_id: boundId } : null,
                }
                if (JSON.stringify(destinations) !== JSON.stringify(saved)) {
                    // Recorded last: a reference to a destination that was never created would send
                    // the next save looking for something that isn't there.
                    await signalsScoutConfigUpdate(String(teamId), config.id, {
                        output_destinations: destinations,
                    })
                    actions.loadScoutConfigs()
                }
                return true
            } catch (error: any) {
                lemonToast.error(`Couldn't update delivery${error?.detail ? `: ${error.detail}` : ''}`)
                return false
            }
        }

        /** Records the name the person typed. Nothing else keeps it (the skill name is derived from
         * the scanner and the template), so this runs for every scout rather than only the ones with
         * a name too long to slug. Best-effort: the scout is already created by this point, so a
         * failure here leaves it named after its skill rather than unsaved. Returns whether the name
         * was recorded, so the create toast can say when it was not. */
        const applyDisplayName = async (config: SignalScoutConfigApi, name: string): Promise<boolean> => {
            const teamId = teamLogic.values.currentTeamId
            const displayName = name.trim()
            if (!teamId || !displayName) {
                return true
            }
            try {
                await signalsScoutConfigUpdate(String(teamId), config.id, { display_name: displayName })
                return true
            } catch {
                return false
            }
        }

        /** Soft-deletes a scout's webhook destination without touching its config, for the delete
         * path where the config is already gone. */
        const clearScoutWebhook = async (
            skillName: string,
            outputDestinations: SignalScoutOutputDestinationsApi | null | undefined
        ): Promise<boolean> => {
            const projectId = teamLogic.values.currentProjectId
            if (!projectId) {
                return false
            }
            try {
                const existing = await findScoutDelivery(String(projectId), skillName, outputDestinations)
                if (existing.webhook) {
                    await hogFunctionsPartialUpdate(String(projectId), existing.webhook.id, {
                        enabled: false,
                        deleted: true,
                    })
                }
                return true
            } catch (error: any) {
                lemonToast.error(`Couldn't remove delivery${error?.detail ? `: ${error.detail}` : ''}`)
                return false
            }
        }

        // Refetch the touched reports only when their id set actually changed — the fleet's
        // runs-window poll fires these actions every cycle, and the key holds equal on no-op polls.
        const refetchReportsIfChanged = (): void => {
            if (values.touchedReportsKey !== cache.touchedReportsKey) {
                cache.touchedReportsKey = values.touchedReportsKey
                actions.loadScoutReports()
            }
        }
        return {
            [scoutFleetLogic.actionTypes.loadScoutConfigsSuccess]: () => {
                actions.setScoutConfigsFailed(false)
                refetchReportsIfChanged()
            },
            [scoutFleetLogic.actionTypes.loadScoutConfigsFailure]: () => actions.setScoutConfigsFailed(true),
            [scoutFleetLogic.actionTypes.loadScoutRunsSuccess]: refetchReportsIfChanged,
            // The overview's root cause prompt opens a create form without the scouts tab having loaded them.
            openCreateModal: () => {
                if (values.scoutTemplates.length === 0 && !values.scoutTemplatesLoading) {
                    actions.loadScoutTemplates()
                }
            },
            loadScoutTemplatesFailure: () => {
                // The form renders nothing without its template, so close it rather than leave the button dead.
                if (values.createTemplateKey) {
                    lemonToast.error("Couldn't load the scout templates. Try again.")
                    actions.closeCreateModal()
                }
            },
            createScout: async ({ form }) => {
                const teamId = teamLogic.values.currentTeamId
                // The template the form was opened from, which the skill name is derived from
                // instead of the typed name. Held until `createScoutFinished` clears it.
                const templateKey = values.createTemplateKey
                if (!teamId || !templateKey || !form.body.trim()) {
                    actions.createScoutFinished()
                    return
                }
                // Through Replay Vision rather than the Signals scout endpoint: this route checks
                // the caller may edit this scanner and records the scout as belonging to it. The
                // Signals endpoint cannot make that check, so it cannot record an owner.
                //
                // Names a previous attempt burned count as taken alongside the loaded roster: a
                // 409 means the name exists on the team even though this tab's roster doesn't show
                // it, either because another tab just created it or because a deleted scout still
                // holds it. Feeding it back lets the next attempt pick the following suffix instead
                // of asking the person to refresh.
                const burnedNames: string[] = []
                const create = async (): Promise<SignalScoutConfigApi> => {
                    const skillName = scoutSkillName(props.scannerName, templateKey, [
                        ...(values.scoutConfigs ?? []).map((config) => config.skill_name),
                        ...burnedNames,
                    ])
                    burnedNames.push(skillName)
                    const result = await visionScannersScoutsCreate(
                        String(teamLogic.values.currentProjectId),
                        props.scannerId,
                        scannerScoutCreatePayload(props.scannerName, {
                            name: skillName,
                            body: form.body,
                            cron: form.cron,
                            outputDestinations: form.outputDestinations,
                            templateKey,
                        })
                    )
                    return result.config
                }
                try {
                    let config: SignalScoutConfigApi | null = null
                    for (let attempt = 0; attempt < 3 && !config; attempt++) {
                        try {
                            config = await create()
                        } catch (error: any) {
                            if (error?.status !== 409 || attempt === 2) {
                                throw error
                            }
                        }
                    }
                    const created = config!
                    const named = await applyDisplayName(created, form.name)
                    const delivered = await reconcileDelivery(created, form)
                    lemonToast.success(
                        delivered && named
                            ? 'Scout created. Its first report arrives after the next scheduled run.'
                            : `Scout created, but ${!named ? "its name wasn't saved" : "its delivery wasn't set up"}. Open its settings to try again.`
                    )
                    actions.loadScoutConfigs()
                } catch (error: any) {
                    // Three names in a row were taken, which no longer happens by accident.
                    const conflict = error?.status === 409 || String(error?.detail ?? '').includes('name')
                    lemonToast.error(
                        conflict
                            ? 'A scout with this name already exists, including deleted ones. Try a different name.'
                            : `Couldn't create the scout${error?.detail ? `: ${error.detail}` : ''}`
                    )
                } finally {
                    actions.createScoutFinished()
                }
            },
            openReport: () => {
                actions.loadOpenedReport()
            },
            openScoutSettings: () => {
                // Both loaders keep their last value while the next read is in flight, and the form
                // seeds from whatever is already there for this scout. Clearing them first makes the
                // form wait for this open's read, so reopening after a conflict cannot seed the body
                // and the version that the conflict already made stale.
                actions.loadSkillPromptSuccess(null)
                actions.loadScoutDeliverySuccess(null)
                actions.loadSkillPrompt()
                actions.loadScoutDelivery()
            },
            // The fleet owns the delete; Replay Vision only has to retire the destination it
            // provisioned. Snapshot the pointer while the config still exists, act once it is gone.
            [scoutFleetLogic.actionTypes.deleteScout]: ({ configId }: { configId: string }) => {
                const config = values.scoutConfigsForScanner.find((candidate) => candidate.id === configId)
                if (config) {
                    cache.deletedDestinations = {
                        ...cache.deletedDestinations,
                        [configId]: { skillName: config.skill_name, destinations: config.output_destinations },
                    }
                }
            },
            // Only after the fleet confirms the delete with the backend: `deleteScoutFinished`
            // also fires on failure, and the destination must outlive a scout that survived.
            [scoutFleetLogic.actionTypes.removeScoutConfigLocally]: async ({ configId }: { configId: string }) => {
                const pending = cache.deletedDestinations?.[configId]
                if (!pending) {
                    return
                }
                delete cache.deletedDestinations[configId]
                if (!(await clearScoutWebhook(pending.skillName, pending.destinations))) {
                    lemonToast.warning('The scout is gone, but its webhook destination is still in Data pipelines.')
                }
            },
            [scoutFleetLogic.actionTypes.deleteScoutFinished]: ({ configId }: { configId: string }) => {
                delete cache.deletedDestinations?.[configId]
            },
            // One save for the whole form: the instructions live on the skill, the schedule and
            // delivery on the config, so a single edit can touch both endpoints.
            saveScoutSettings: async ({ form }) => {
                const teamId = teamLogic.values.currentTeamId
                const projectId = teamLogic.values.currentProjectId
                const config = values.scoutConfigsForScanner.find(
                    (candidate) => candidate.skill_name === values.settingsSkillName
                )
                // Read with the config, before the first await. Every request below can outlive the
                // modal that started it, and the user can open another scout meanwhile, so a later
                // read would return that scout's instructions and version instead of this one's.
                const prompt = values.skillPrompt
                const formId = values.settingsFormId
                if (!teamId || !projectId || !config || !form.body.trim()) {
                    actions.saveScoutSettingsFinished()
                    return
                }
                // Without this scout's own instructions there is no version to publish against, and
                // no way to tell an edited body from an unchanged one. Saving the rest would drop
                // the instruction edit and still report the whole save as done.
                if (!prompt || prompt.skillName !== config.skill_name) {
                    lemonToast.error(
                        "Couldn't read this scout's current instructions. Close the settings and open them again."
                    )
                    actions.saveScoutSettingsFinished()
                    return
                }
                try {
                    const configUpdates: Record<string, unknown> = {}
                    if (form.name.trim() !== scoutDisplayName(config)) {
                        configUpdates.display_name = form.name.trim()
                    }
                    if (form.cron !== config.run_cron_schedule) {
                        configUpdates.run_cron_schedule = form.cron
                    }
                    if (
                        JSON.stringify(form.outputDestinations ?? {}) !==
                        JSON.stringify(config.output_destinations ?? {})
                    ) {
                        configUpdates.output_destinations = form.outputDestinations ?? {}
                    }
                    if (Object.keys(configUpdates).length > 0) {
                        const updated = await signalsScoutConfigUpdate(String(teamId), config.id, configUpdates)
                        // A retry after a conflict reads from the store before loadScoutConfigs
                        // lands, so the store has to hold this save already.
                        actions.patchScoutConfigLocally(config.id, updated)
                        actions.loadScoutConfigs()
                    }
                    // Reads the destination from the id the config records, so a retry after a
                    // partial failure patches what exists instead of provisioning a second one.
                    // A failure here must not hold the instructions back: the destination lives in
                    // Data pipelines, and a scout that already delivers pays a read and a write on
                    // every save, so an unrelated outage there would block every instruction edit.
                    const delivered = await reconcileDelivery(config, form)
                    // A body edit publishes a new skill version, so the API rejects it without the
                    // version the form was read at. It runs last because it is the only call here a
                    // concurrent edit can reject, and the rename, the schedule and the delivery must
                    // not go down with it.
                    if (form.body !== prompt.body) {
                        const published = await llmSkillsNamePartialUpdate(String(projectId), config.skill_name, {
                            body: form.body,
                            base_version: prompt.latestVersion,
                        })
                        // A second save from the same open modal must not send the version this one
                        // already replaced. Only while that same form is on screen: a save that
                        // outlives its own modal would leave this body under whatever form is open
                        // now, which can be another scout or the same scout opened again.
                        if (values.settingsFormId === formId) {
                            actions.loadSkillPromptSuccess({
                                skillName: config.skill_name,
                                body: published.body,
                                latestVersion: published.version,
                            })
                        }
                    }
                    if (!delivered) {
                        // reconcileDelivery already said what failed. Leaving the form open keeps the
                        // user's delivery edits in front of them instead of closing over the failure.
                        // Everything else is saved by now, so a retry repeats only the delivery.
                        return
                    }
                    lemonToast.success('Scout updated. Changes take effect on its next run.')
                    // Same reason: closing whatever is open now would discard a draft the user
                    // started after abandoning this save.
                    if (values.settingsFormId === formId) {
                        actions.closeScoutSettings()
                    }
                } catch (error: any) {
                    if (error?.status !== 409) {
                        lemonToast.error(`Couldn't save the scout${error?.detail ? `: ${error.detail}` : ''}`)
                        return
                    }
                    // Re-read so latestVersion advances. The modal seeds once, so the edit stays.
                    if (values.settingsFormId === formId) {
                        actions.loadSkillPrompt()
                    }
                    lemonToast.error(
                        'These instructions changed somewhere else while you were editing. Your edits are still here. Save again to publish them over the current version.'
                    )
                } finally {
                    actions.saveScoutSettingsFinished()
                }
            },
        }
    }),

    afterMount(({ actions, cache, values }) => {
        // The fleet logic loads configs on its own mount, but the runs window and the metadata it
        // polls only while the fleet list is open. This page reads both: runs carry the reports each
        // scout filed, metadata carries whether scouts run for this project at all.
        actions.loadScoutRuns()
        actions.loadScoutMetadata()
        // The fleet may have loaded before this logic mounted, so resolve the initial report set here.
        cache.touchedReportsKey = values.touchedReportsKey
        actions.loadScoutReports()
    }),
])
