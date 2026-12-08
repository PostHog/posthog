import {
    LogicWrapper,
    MakeLogicType,
    actions,
    afterMount,
    beforeUnmount,
    connect,
    kea,
    key,
    listeners,
    path,
    props,
    reducers,
    selectors,
} from 'kea'
import type { DeepPartial, FieldName } from 'kea-forms/lib'
import { loaders } from 'kea-loaders'
import { router } from 'kea-router'
import posthog from 'posthog-js'

import api from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { objectsEqual } from 'lib/utils/objects'
import { organizationLogic } from 'scenes/organizationLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { NodeKind, type RecordingsQuery } from '~/queries/schema/schema-general'

import type { ExperimentBasicApi } from 'products/experiments/frontend/generated/api.schemas'

import { visionScannersDraftCreate } from '../generated/api'
import type { DraftScannerResponseApi, ScannerCreationMethodEnumApi, VisionQuotaApi } from '../generated/api.schemas'
import type { ScannerExperimentScopeApi, ScannerTypeEnumApi } from '../generated/api.schemas'
import { visionQuotaLogic } from '../logics/visionQuotaLogic'
import { freeCreditsLeft } from '../utils/quotaProjection'
import {
    ExperimentScannerContext,
    buildExperimentTargeting,
    experimentScannerName,
    experimentScannerQuery,
    parseExperimentScannerParams,
    ExperimentPrefillMode,
    prefillScannerForExperiment,
    ScannerExperimentScope,
    reconcileVariantKey,
    scannerScopeEnabled,
} from './experimentTargeting'
import { newScanner } from './newScanner'
import { ReplayScannerLogicProps, omitStamps, replayScannerLogic } from './replayScannerLogic'
import { clearScannerDraft, readScannerDraft, writeScannerDraft } from './scannerDraft'
import { scannerEditorSceneLogic, scannerStepUrl } from './scannerEditorSceneLogic'
import { consumeScannerGoalDraftIntent, consumeScannerHandoffIntent } from './scannerHandoffIntent'
import { ExperimentScannerConfig, ScannerConfig, ScannerFormValues, ScannerType, defaultScannerName } from './types'

// The filter UI spreads each of these straight into its list of filter values, so a string here
// renders one filter per character instead of failing.
const PREFILL_QUERY_LIST_FIELDS = [
    'events',
    'actions',
    'properties',
    'console_log_filters',
    'having_predicates',
] as const

function isValidPrefillQuery(parsed: unknown): parsed is RecordingsQuery {
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return false
    }
    const query = parsed as Record<string, unknown>
    if ('kind' in query && query.kind !== NodeKind.RecordingsQuery) {
        return false
    }
    return PREFILL_QUERY_LIST_FIELDS.every((field) => !(field in query) || Array.isArray(query[field]))
}

/**
 * A `RecordingsQuery` handed to the new-scanner wizard via `?filters=<url-encoded JSON>`, used by
 * cross-sell entry points (e.g. "save these filters as a scanner" in the replay playlist) to seed
 * the scanner's query. Returns null on a missing, unparseable, or wrong-shaped param so a malformed
 * link just opens the blank wizard rather than throwing or rendering nonsense filters.
 */
function prefillQueryFromUrl(): RecordingsQuery | null {
    const value = router.values.searchParams.filters
    if (typeof value !== 'string' || !value) {
        return null
    }
    try {
        const parsed = JSON.parse(value)
        return isValidPrefillQuery(parsed) ? parsed : null
    } catch {
        return null
    }
}

/** Until experiment scanners ship, the experiment entry points keep creating legacy targeting. */
function experimentScannersEnabled(): boolean {
    return !!featureFlagLogic.values.featureFlags[FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]
}

/** Scope wins when both flags are on: the experiment type is retired under it, so naming that type would build a payload the API refuses. */
function experimentPrefillMode(): ExperimentPrefillMode {
    if (scannerScopeEnabled()) {
        return 'scope'
    }
    return experimentScannersEnabled() ? 'experimentType' : 'legacyTargeting'
}

/** Under the scope flag both older stores are refused on write, so a drafted experiment has to carry a scope instead. */
function draftedExperimentStore(
    mode: ExperimentPrefillMode,
    draftedExperiment: ScannerExperimentScope | null,
    context: ExperimentScannerContext | null,
    draftedScope: ScannerExperimentScopeApi | null = null,
    wantedAnExperiment: boolean = false
): Partial<ScannerFormValues> {
    const experimentId = draftedExperiment?.experimentId ?? (context ? (context.experiment.id as number) : null)
    if (mode === 'scope') {
        // The drafter's own scope wins: it names the variants the budget was sized against, which
        // a scope rebuilt from the prefill cannot know until the experiment loads.
        if (draftedScope) {
            return { experiment_targeting: null, scope: draftedScope }
        }
        const variants = draftedExperiment?.variants ?? (context?.variantKey ? [context.variantKey] : null)
        return {
            experiment_targeting: null,
            // The experiment is not loaded yet, so the full variant set is unknown; the save fills
            // it in from the context the editor has by then.
            //
            // A draft that asked for an experiment but carries no id keeps the kind without one, so
            // the editor's scope validator blocks the save and the picker asks for the experiment.
            // Writing null instead would read as "no scope", which the API stores as a scanner that
            // watches every session the filters match.
            scope: experimentId
                ? { kind: 'experiment' as const, experiment_id: experimentId, ...(variants ? { variants } : {}) }
                : wantedAnExperiment
                  ? // The same experiment-less stub the editor writes when someone picks "An
                    // experiment" before naming one. The generated type requires an id because the
                    // API does, so a pending scope cannot be expressed in it; the form holds the
                    // intent until the picker fills it in, and `experiment_id: int = Field(ge=1)`
                    // refuses it server-side if it ever escapes.
                    ({
                        kind: 'experiment',
                        experiment_id: null,
                        variants: null,
                    } as unknown as ScannerExperimentScopeApi)
                  : null,
        }
    }
    if (mode === 'experimentType') {
        return { experiment_targeting: null }
    }
    return {
        experiment_targeting: draftedExperiment
            ? { experiment_id: draftedExperiment.experimentId, variant: draftedExperiment.variants?.[0] ?? null }
            : context
              ? buildExperimentTargeting(context)
              : null,
    }
}

function draftExperimentScope(goalDraft: DraftScannerResponseApi): ScannerExperimentScope | null {
    if (goalDraft.scanner_type !== 'experiment') {
        return null
    }
    const config = goalDraft.scanner_config as ExperimentScannerConfig
    return config.experiment_id ? { experimentId: config.experiment_id, variants: config.variants ?? null } : null
}

/** A draft that watches an experiment becomes the experiment type, keeping the drafted prompt as its focus. */
function draftScannerTypeAndConfig(
    goalDraft: DraftScannerResponseApi,
    draftedExperiment: ScannerExperimentScope | null,
    context: ExperimentScannerContext | null
): Pick<ScannerFormValues, 'scanner_type' | 'scanner_config'> {
    const draftConfig = goalDraft.scanner_config as ScannerConfig
    const scope =
        draftedExperiment ??
        (context
            ? {
                  experimentId: context.experiment.id as number,
                  variants: context.variantKey ? [context.variantKey] : null,
              }
            : null)
    if (!scope) {
        return { scanner_type: goalDraft.scanner_type as ScannerType, scanner_config: draftConfig } as Pick<
            ScannerFormValues,
            'scanner_type' | 'scanner_config'
        >
    }
    return {
        scanner_type: 'experiment',
        scanner_config: {
            prompt: draftConfig.prompt,
            length: ('length' in draftConfig && draftConfig.length) || 'medium',
            experiment_id: scope.experimentId,
            variants: scope.variants,
            balance_variants: true,
        },
    }
}

/** Without the experiment type, a drafted experiment scanner becomes the summarizer it is built on, and its
 * experiment moves to legacy targeting. */
function legacyDraftTypeAndConfig(
    goalDraft: DraftScannerResponseApi
): Pick<ScannerFormValues, 'scanner_type' | 'scanner_config'> {
    if (goalDraft.scanner_type !== 'experiment') {
        return {
            scanner_type: goalDraft.scanner_type as ScannerType,
            scanner_config: goalDraft.scanner_config as ScannerConfig,
        } as Pick<ScannerFormValues, 'scanner_type' | 'scanner_config'>
    }
    const config = goalDraft.scanner_config as ExperimentScannerConfig
    return { scanner_type: 'summarizer', scanner_config: { prompt: config.prompt, length: config.length ?? 'medium' } }
}

export type GoalSpendMode = 'free' | 'budget'

/** Prefills the typed budget at the org's free monthly credits; empty until the quota loads, or with none to offer. */
export function defaultGoalBudget(quota: VisionQuotaApi | null): number | null {
    return quota?.free_monthly_credits || null
}

/** The spend a goal draft is sized to. The server sizes a free-only draft to the free credits it can spend. */
export type GoalDraftSpend = { freeOnly: true } | { monthlyCreditBudget: number }

export interface GoalDraftRequest {
    goal: string
    spend: GoalDraftSpend
    templateKey?: string
    experimentId?: number
}

/** Kept only when it is a slug the create API accepts, so a telemetry value can never block a save. */
function scannerEntryPoint(value: unknown): string | null {
    return typeof value === 'string' && /^[a-z0-9_]{1,64}$/.test(value) ? value : null
}

export interface GoalSpendChoice {
    mode: GoalSpendMode
    spend: GoalDraftSpend | null
    freeDisabledReason: string | null
}

/** One answer for the goal flow and the armed-goal draft, so neither drafts a free scanner with no free credits. */
export function goalSpendChoice(
    mode: GoalSpendMode,
    budgetInput: number | null,
    quota: VisionQuotaApi | null
): GoalSpendChoice {
    const left = freeCreditsLeft(quota)
    // No free ceiling and no limit means every credit is free, which gives a free-only draft nothing to size to.
    const freeDisabledReason =
        quota?.free_monthly_credits === null && quota.credit_limit === null
            ? 'Every credit is free on your plan, so set a monthly budget to size this scanner'
            : left !== null && left <= 0
              ? 'Your organization has used its free credits for this billing period'
              : null
    const effectiveMode = freeDisabledReason ? 'budget' : mode
    return {
        mode: effectiveMode,
        spend:
            effectiveMode === 'free'
                ? { freeOnly: true }
                : budgetInput != null
                  ? { monthlyCreditBudget: budgetInput }
                  : null,
        freeDisabledReason,
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerWizardLogicValues {
    experimentContext: ExperimentScannerContext | null // replayScannerLogic
    linkedExperimentContext: ExperimentScannerContext | null // replayScannerLogic
    originalScanner: ScannerFormValues | null // replayScannerLogic
    scanner: ScannerFormValues // replayScannerLogic
    quota: VisionQuotaApi | null // visionQuotaLogic
    creationMethod: ScannerCreationMethodEnumApi
    entryPoint: string | null
    goalBudgetEdit: {
        budget: number | null
    } | null
    goalBudgetInput: number | null
    goalDraft: DraftScannerResponseApi | null
    goalDraftBaseline: ScannerFormValues | null
    goalDraftInput: string
    goalDraftLoading: boolean
    goalDraftQuery: RecordingsQuery | null
    goalExperiment: ExperimentBasicApi | null
    goalSpendMode: GoalSpendMode
    scannerDraftSavedAt: number | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerWizardLogicActions {
    discardScannerDraft: () => {
        value: true
    } // replayScannerLogic
    linkExperimentContext: (context: ExperimentScannerContext) => {
        context: ExperimentScannerContext
    } // replayScannerLogic
    loadScanner: () => {
        value: true
    } // replayScannerLogic
    loadScannerSuccess: (scanner: ScannerFormValues) => {
        scanner: ScannerFormValues
    } // replayScannerLogic
    rebuildExperimentContext: (linkedExperimentId?: number | null | undefined) => {
        linkedExperimentId: number | null
    } // replayScannerLogic
    resetScanner: (values?: ScannerFormValues | undefined) => {
        values?: ScannerFormValues
    } // replayScannerLogic
    scannerSaved: (scanner: ScannerFormValues) => {
        scanner: ScannerFormValues
    } // replayScannerLogic
    setExperimentContext: (context: ExperimentScannerContext | null) => {
        context: ExperimentScannerContext | null
    } // replayScannerLogic
    setScannerType: (scannerType: ScannerTypeEnumApi) => {
        scannerType: ScannerTypeEnumApi
    } // replayScannerLogic
    setScannerValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    } // replayScannerLogic
    setScannerValues: (values: DeepPartial<ScannerFormValues>) => {
        values: DeepPartial<ScannerFormValues>
    } // replayScannerLogic
    draftScannerFromGoal: (request: GoalDraftRequest) => {
        request: GoalDraftRequest
    }
    draftScannerFromGoalFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    draftScannerFromGoalSuccess: (
        goalDraft: DraftScannerResponseApi | null,
        payload?: {
            request: GoalDraftRequest
        }
    ) => {
        goalDraft: DraftScannerResponseApi | null
        payload?: {
            request: GoalDraftRequest
        }
    }
    setCreationMethod: (creationMethod: ScannerCreationMethodEnumApi) => {
        creationMethod: ScannerCreationMethodEnumApi
    }
    setEntryPoint: (entryPoint: string | null) => {
        entryPoint: string | null
    }
    setGoalBudgetInput: (budget: number | null) => {
        budget: number | null
    }
    setGoalDraftBaseline: (baseline: ScannerFormValues | null) => {
        baseline: ScannerFormValues | null
    }
    setGoalDraftInput: (goal: string) => {
        goal: string
    }
    setGoalDraftQuery: (query: RecordingsQuery | null) => {
        query: RecordingsQuery | null
    }
    setGoalExperiment: (experiment: ExperimentBasicApi | null) => {
        experiment: ExperimentBasicApi | null
    }
    setGoalSpendMode: (mode: GoalSpendMode) => {
        mode: GoalSpendMode
    }
    setScannerDraftSavedAt: (savedAt: number | null) => {
        savedAt: number | null
    }
    startFromScratch: () => {
        value: true
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerWizardLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        goalBudgetInput: (
            goalBudgetEdit: {
                budget: number | null
            } | null,
            quota: VisionQuotaApi | null
        ) => number | null
    }
}

export type scannerWizardLogicType = MakeLogicType<
    scannerWizardLogicValues,
    scannerWizardLogicActions,
    ReplayScannerLogicProps,
    scannerWizardLogicMeta
>

/** The new-scanner wizard: the goal draft, its spend inputs, how the form was built, and the saved draft. It
 * shares the scanner logic's key and does nothing for a saved scanner. */
export const scannerWizardLogic: LogicWrapper<scannerWizardLogicType> = kea<scannerWizardLogicType>([
    path(['products', 'replay_vision', 'frontend', 'replay_scanners', 'scannerWizardLogic']),
    props({} as ReplayScannerLogicProps),
    key((props) => props.id),
    connect((props: ReplayScannerLogicProps) => ({
        values: [
            replayScannerLogic(props),
            ['scanner', 'originalScanner', 'experimentContext', 'linkedExperimentContext'],
            visionQuotaLogic,
            ['quota'],
        ],
        actions: [
            replayScannerLogic(props),
            [
                'loadScanner',
                'loadScannerSuccess',
                'setScannerValue',
                'setScannerValues',
                'setScannerType',
                'resetScanner',
                'setExperimentContext',
                'linkExperimentContext',
                'rebuildExperimentContext',
                'discardScannerDraft',
                'scannerSaved',
            ],
        ],
    })),

    actions({
        startFromScratch: true,
        setScannerDraftSavedAt: (savedAt: number | null) => ({ savedAt }),
        draftScannerFromGoal: (request: GoalDraftRequest) => ({ request }),
        setGoalDraftInput: (goal: string) => ({ goal }),
        setGoalExperiment: (experiment: ExperimentBasicApi | null) => ({ experiment }),
        setGoalBudgetInput: (budget: number | null) => ({ budget }),
        setGoalSpendMode: (mode: GoalSpendMode) => ({ mode }),
        setGoalDraftQuery: (query: RecordingsQuery | null) => ({ query }),
        setEntryPoint: (entryPoint: string | null) => ({ entryPoint }),
        setGoalDraftBaseline: (baseline: ScannerFormValues | null) => ({ baseline }),
        setCreationMethod: (creationMethod: ScannerCreationMethodEnumApi) => ({ creationMethod }),
    }),

    loaders(({ values }) => ({
        goalDraft: [
            null as DraftScannerResponseApi | null,
            {
                // Errors surface through draftScannerFromGoalFailure; kea-loaders dispatches it for us.
                draftScannerFromGoal: async ({ request: { goal, spend, experimentId } }) => {
                    const teamId = teamLogic.values.currentTeamId
                    if (!teamId || !goal.trim()) {
                        return values.goalDraft
                    }
                    return await visionScannersDraftCreate(String(teamId), {
                        goal: goal.trim(),
                        // The server sizes a free-only draft to the free credits itself.
                        ...('freeOnly' in spend
                            ? { free_only: true }
                            : { monthly_credit_budget: spend.monthlyCreditBudget }),
                        experiment_id: experimentId,
                        ...(values.goalDraftQuery ? { query: values.goalDraftQuery } : {}),
                    })
                },
            },
        ],
    })),

    reducers({
        scannerDraftSavedAt: [
            null as number | null,
            {
                setScannerDraftSavedAt: (_, { savedAt }) => savedAt,
            },
        ],
        goalDraftInput: [
            '',
            {
                setGoalDraftInput: (_, { goal }) => goal,
                // Kept through a successful draft so "Start over" on the review step returns with the goal
                // still there to edit. Starting from scratch, a discard, or a save ends that goal.
                startFromScratch: () => '',
                discardScannerDraft: () => '',
                scannerSaved: () => '',
            },
        ],
        // Picked from the goal flow's experiment starter, and sent with the goal even after the goal is edited.
        goalExperiment: [
            null as ExperimentBasicApi | null,
            {
                setGoalExperiment: (_, { experiment }) => experiment,
                startFromScratch: () => null,
                discardScannerDraft: () => null,
                scannerSaved: () => null,
            },
        ],
        // What the person typed into the goal flow's budget input; null until they edit it.
        goalBudgetEdit: [
            null as { budget: number | null } | null,
            {
                setGoalBudgetInput: (_, { budget }) => ({ budget }),
            },
        ],
        goalSpendMode: [
            'free' as GoalSpendMode,
            {
                setGoalSpendMode: (_, { mode }) => mode,
            },
        ],
        // Kept through a failed draft, so a retry from the goal page still watches the chosen recordings.
        goalDraftQuery: [
            null as RecordingsQuery | null,
            {
                setGoalDraftQuery: (_, { query }) => query,
                startFromScratch: () => null,
                discardScannerDraft: () => null,
                scannerSaved: () => null,
            },
        ],
        // Kept through a path switch, because a person who builds by hand after the AI flow still started there.
        entryPoint: [
            null as string | null,
            {
                setEntryPoint: (_, { entryPoint }) => entryPoint,
                discardScannerDraft: () => null,
                scannerSaved: () => null,
            },
        ],
        // Starting from scratch replaces the drafted form, so its rationale no longer describes the config.
        goalDraft: [
            null as DraftScannerResponseApi | null,
            {
                startFromScratch: () => null,
            },
        ],
        // The form as the AI draft filled it, so the save can report what the person changed on review.
        goalDraftBaseline: [
            null as ScannerFormValues | null,
            {
                setGoalDraftBaseline: (_, { baseline }) => baseline,
                draftScannerFromGoal: () => null,
                startFromScratch: () => null,
                discardScannerDraft: () => null,
                scannerSaved: () => null,
            },
        ],
        // How the form standing in front of the user was built, sent with the create request so the
        // saved scanner can be attributed. Last path taken wins, because each of these replaces the
        // form: someone who drafts with AI and then starts from scratch saved a hand-built scanner.
        creationMethod: [
            'scratch' as ScannerCreationMethodEnumApi,
            {
                draftScannerFromGoal: () => 'ai' as ScannerCreationMethodEnumApi,
                startFromScratch: () => 'scratch' as ScannerCreationMethodEnumApi,
                setCreationMethod: (_, { creationMethod }) => creationMethod,
            },
        ],
    }),

    selectors({
        // The monthly credit budget input on the goal-based creation flow, used when the person sets a budget.
        goalBudgetInput: [
            (s) => [s.goalBudgetEdit, s.quota],
            (edit: { budget: number | null } | null, quota: VisionQuotaApi | null): number | null =>
                edit ? edit.budget : defaultGoalBudget(quota),
        ],
    }),

    listeners(({ actions, props, values, cache }) => {
        const persistDraft = (): void => {
            if (props.id !== 'new' || cache.restoringDraft) {
                return
            }
            const teamId = teamLogic.findMounted()?.values.currentTeamId
            if (!teamId || !values.scanner || !values.originalScanner) {
                return
            }
            if (objectsEqual(omitStamps(values.scanner), omitStamps(values.originalScanner))) {
                clearScannerDraft()
                actions.setScannerDraftSavedAt(null)
                return
            }
            const linkedExperimentId = values.linkedExperimentContext?.experiment.id
            const savedAt = writeScannerDraft(
                teamId,
                values.scanner,
                typeof linkedExperimentId === 'number' ? linkedExperimentId : null,
                { creationMethod: values.creationMethod, goalDraftBaseline: values.goalDraftBaseline }
            )
            if (savedAt === null) {
                // A failed write leaves any older draft behind; drop it so it can't resurrect stale edits.
                clearScannerDraft()
            }
            cache.draftTouched = savedAt !== null
            // Recorded here for the resume toast. By the time the scene unmounts the router already
            // points at wherever the user navigated, so the step has to be captured while editing.
            cache.lastEditedStep = scannerEditorSceneLogic.findMounted()?.values.step ?? cache.lastEditedStep
            actions.setScannerDraftSavedAt(savedAt)
        }
        return {
            loadScanner: async () => {
                if (props.id !== 'new') {
                    return
                }
                const teamId = teamLogic.findMounted()?.values.currentTeamId
                const draft = teamId ? readScannerDraft(teamId) : null
                const teamName = teamLogic.findMounted()?.values.currentTeam?.name
                const experimentParams = parseExperimentScannerParams(router.values.searchParams)
                const goalParam =
                    typeof router.values.searchParams.goal === 'string' ? router.values.searchParams.goal.trim() : ''
                // Consumed unconditionally on every wizard entry: a cross-product hand-off must
                // not stay armed for the rest of the tab session and prefill a later,
                // unrelated wizard visit.
                const handoff = consumeScannerHandoffIntent()
                const armedGoal = consumeScannerGoalDraftIntent()
                const entryPoint = scannerEntryPoint(
                    handoff?.source ?? armedGoal?.source ?? router.values.searchParams.entry_point
                )
                if (entryPoint) {
                    actions.setEntryPoint(entryPoint)
                }
                // Prefill precedence: a cross-product hand-off (a whole scanner, armed by an
                // in-tab click moments before navigation), then an experiment deep link, then
                // an explicit ?filters= query (both carry fully built state), then a saved
                // draft, then the free-text goal. A URL carrying both ?filters= and ?goal=
                // deterministically takes the filters and drops the goal.
                const hasFiltersPrefill = 'filters' in router.values.searchParams
                const prefillQuery = prefillQueryFromUrl()
                // Strip the params the wizard has now consumed so a reload doesn't re-run the prefill
                // over the user's edits: the experiment deep-link params, the goal param, and the
                // `?filters=` prefill. One replace covers all of them and preserves the URL hash,
                // which a second back-to-back replace would drop.
                const nextParams = { ...router.values.searchParams }
                if (experimentParams) {
                    delete nextParams.experiment
                    delete nextParams.variant
                }
                if (nextParams.goal !== undefined) {
                    delete nextParams.goal
                }
                if ('filters' in nextParams) {
                    delete nextParams.filters
                }
                if ('entry_point' in nextParams) {
                    delete nextParams.entry_point
                }
                if (Object.keys(nextParams).length !== Object.keys(router.values.searchParams).length) {
                    router.actions.replace(router.values.location.pathname, nextParams, router.values.hashParams)
                }
                if (handoff) {
                    posthog.capture('replay_vision_scanner_creation_started', {
                        creation_method: 'handoff',
                        template_key: null,
                        source: handoff.source,
                        entry_point: values.entryPoint,
                    })
                    // Same fresh-intent rule as the experiment deep link: the hand-off was
                    // armed by a click moments before navigation, so it outranks a saved
                    // draft; restoringDraft guards persistDraft so the prefill can't clobber
                    // that draft.
                    cache.restoringDraft = true
                    try {
                        actions.loadScannerSuccess(newScanner(teamName))
                        actions.setScannerValues(handoff.scanner)
                    } finally {
                        cache.restoringDraft = false
                    }
                    return
                }
                if (experimentParams) {
                    // The two deep links combine rather than compete: the replay filters entry
                    // point sends targeting and filters together, because exposure can't ride
                    // inside `query` and dropping either one silently rescopes the scanner.
                    // A blank start carries the monitor's default name, which reads wrong once the
                    // prefill turns it into an experiment scanner.
                    const experimentBase = {
                        ...newScanner(teamName),
                        ...(experimentScannersEnabled() ? { name: defaultScannerName(teamName, 'experiment') } : {}),
                        ...(prefillQuery ? { query: prefillQuery } : {}),
                    }
                    // An experiment deep link expresses fresh intent, so it outranks a saved
                    // draft; restoringDraft guards persistDraft so the prefill can't clobber the
                    // draft this user may already have for the next plain entry.
                    cache.restoringDraft = true
                    try {
                        const experiment = await api.experiments.get(experimentParams.experimentId)
                        const context: ExperimentScannerContext = {
                            experiment,
                            variantKey: reconcileVariantKey(experiment, experimentParams.variantKey),
                        }
                        const prefilled = prefillScannerForExperiment(experimentBase, context, experimentPrefillMode())
                        // Set the context only after the prefill is built, so a throw inside it
                        // doesn't leave a dangling context that the next startFromScratch re-applies.
                        actions.linkExperimentContext(context)
                        actions.loadScannerSuccess(prefilled)
                    } catch {
                        // Clear any context a partial run left set before surfacing the failure.
                        actions.setExperimentContext(null)
                        lemonToast.error("Couldn't load the experiment. Set recording filters manually instead.")
                        // Keep the filters that came with the link: they're the part of the
                        // hand-off that survived, and re-entering them by hand is the fallback.
                        actions.loadScannerSuccess(experimentBase)
                    } finally {
                        cache.restoringDraft = false
                    }
                    return
                }
                // A `?filters=` deep link expresses fresh intent (e.g. "save these playlist
                // filters as a scanner"), so it seeds the query and outranks a saved draft;
                // restoringDraft guards persistDraft so the prefill can't delete that draft.
                if (prefillQuery) {
                    cache.restoringDraft = true
                    try {
                        actions.loadScannerSuccess({ ...newScanner(teamName), query: prefillQuery })
                    } finally {
                        cache.restoringDraft = false
                    }
                    return
                }
                cache.restoringDraft = true
                try {
                    actions.loadScannerSuccess(newScanner(teamName))
                    if (draft) {
                        actions.setScannerValues(draft.scanner)
                        actions.setScannerDraftSavedAt(draft.savedAt)
                        if (draft.provenance) {
                            actions.setCreationMethod(draft.provenance.creationMethod)
                            actions.setGoalDraftBaseline(draft.provenance.goalDraftBaseline)
                        }
                        // A draft made from an experiment prefill carries targeting the
                        // loadScannerSuccess above (a bare newScanner) didn't see. A draft started
                        // from an experiment link restores that link, so the wizard stays locked.
                        actions.rebuildExperimentContext(draft.linkedExperimentId)
                    }
                } finally {
                    cache.restoringDraft = false
                }
                // The goal only prefills the AI box, so a crafted external ?goal= link can neither
                // spend the user's AI allowance nor overwrite saved work without an explicit click.
                if (goalParam && !hasFiltersPrefill) {
                    actions.setGoalDraftInput(goalParam)
                }
                const consented = !!organizationLogic.values.currentOrganization?.is_ai_data_processing_approved
                if (armedGoal && !hasFiltersPrefill && consented && !values.goalDraftLoading) {
                    actions.setGoalDraftInput(armedGoal.goal)
                    if (armedGoal.query) {
                        actions.setGoalDraftQuery(armedGoal.query)
                    }
                    if (armedGoal.spend) {
                        // Mirrored into the goal page's controls, so a failed draft offers the same choice again.
                        actions.setGoalSpendMode('freeOnly' in armedGoal.spend ? 'free' : 'budget')
                        if ('monthlyCreditBudget' in armedGoal.spend) {
                            actions.setGoalBudgetInput(armedGoal.spend.monthlyCreditBudget)
                        }
                    }
                    const spend =
                        armedGoal.spend ??
                        goalSpendChoice(
                            values.goalSpendMode,
                            values.goalBudgetInput,
                            visionQuotaLogic.findMounted()?.values.quota ?? null
                        ).spend
                    // With no budget to size it to, the goal stays in the box for the person to finish.
                    if (spend) {
                        actions.draftScannerFromGoal({
                            goal: armedGoal.goal,
                            spend,
                        })
                    }
                }
            },

            setScannerType: () => {
                persistDraft()
            },

            // Fires on request rather than result, so failed drafts still count as entering the AI path.
            draftScannerFromGoal: ({ request: { goal, templateKey, spend } }) => {
                posthog.capture('replay_vision_scanner_creation_started', {
                    creation_method: 'ai',
                    // Set when a starter wrote the goal and it was sent unedited, or when an experiment was picked,
                    // so the funnel can split typed goals from starter ones.
                    template_key: templateKey ?? null,
                    entry_point: values.entryPoint,
                    query_pinned: !!values.goalDraftQuery,
                    spend_mode: 'freeOnly' in spend ? 'free' : 'budget',
                    // The goal is customer text, so only its length is captured.
                    goal_length: goal.trim().length,
                })
                // Land on the overview immediately, in its skeleton state, so the wait reads as
                // progress rather than a stuck button.
                router.actions.push(urls.replayVisionScannerOverview('new'))
            },

            // A successful AI draft seeds the wizard form, which the overview then shows for review.
            draftScannerFromGoalSuccess: ({ goalDraft, payload }) => {
                if (!goalDraft) {
                    return
                }
                // The model call can take a while; if the user navigated away from the overview
                // skeleton meanwhile, their newer state wins and the stale draft is dropped.
                if (!router.values.location.pathname.endsWith(urls.replayVisionScannerOverview('new'))) {
                    return
                }
                // An experiment prefill (experiment type, scoped name, test-account setting) has to
                // survive the AI draft the same way it survives a fresh start, or a scanner started
                // from an experiment would end up watching every visitor instead of the participants.
                // A draft that named an experiment itself is fresher intent, so it wins.
                // The backend decides at draft time whether a scope comes back; reading the page's
                // own flag instead would drop a scope the two disagree about.
                const prefillMode = goalDraft.scope ? 'scope' : experimentPrefillMode()
                const draftedExperiment = draftExperimentScope(goalDraft)
                // Under the flag the draft names its experiment in `scope`, where the legacy reader
                // finds nothing. Read as no draft, the prefill's own experiment would keep its name
                // and query over a draft that chose another one, costed against other participants.
                const draftNamedAnExperiment = !!draftedExperiment || !!goalDraft.scope
                const linkedContext = values.linkedExperimentContext
                const context = draftNamedAnExperiment ? null : linkedContext
                if (values.experimentContext && (draftNamedAnExperiment || !linkedContext)) {
                    // rebuildExperimentContext keeps a card whose experiment id already matches, so a
                    // draft that renames the variant would leave the Recordings step showing the old
                    // one while the scanner saves the new one. Drop the card and let it rebuild.
                    actions.setExperimentContext(null)
                }
                const freeOnlyDraft = !!goalDraft.free_only
                const base = newScanner(teamLogic.values.currentTeam?.name)
                actions.resetScanner(context ? prefillScannerForExperiment(base, context, prefillMode) : base)
                const draftQuery = goalDraft.query as RecordingsQuery | undefined
                // Applied as form values (not baked into the reset) so the draft persists like hand-edited
                // input and survives a reload of the configure step.
                actions.setScannerValues({
                    // Saved with the scanner, so it keeps the intent it was drafted from.
                    goal: payload?.request.goal.trim() || null,
                    name: context ? experimentScannerName(goalDraft.name, context.experiment.name) : goalDraft.name,
                    description: goalDraft.description,
                    ...(prefillMode === 'experimentType'
                        ? draftScannerTypeAndConfig(goalDraft, draftedExperiment, context)
                        : legacyDraftTypeAndConfig(goalDraft)),
                    // The drafted session filter (when the goal mapped to real screens or events); the
                    // triggers step shows it for review like any hand-picked filter. Under an
                    // experiment prefill it keeps that experiment's test-account setting.
                    ...(draftQuery
                        ? {
                              query: context
                                  ? { ...draftQuery, ...experimentScannerQuery(context.experiment) }
                                  : draftQuery,
                          }
                        : {}),
                    // The sampling rate the draft solved; a draft whose costing failed keeps the wizard default.
                    ...(goalDraft.sampling_rate != null ? { sampling_rate: goalDraft.sampling_rate } : {}),
                    // The model the draft chose for the goal, and the credit cap set to the stated
                    // budget. credit_limit_enabled is UI-only form state, so turn it on alongside.
                    ...(goalDraft.model ? { model: goalDraft.model } : {}),
                    ...(freeOnlyDraft
                        ? { free_only: true, credit_limit: null, credit_limit_enabled: false }
                        : goalDraft.credit_limit != null
                          ? { credit_limit: goalDraft.credit_limit, credit_limit_enabled: true }
                          : {}),
                    ...draftedExperimentStore(
                        prefillMode,
                        draftedExperiment,
                        context,
                        goalDraft.scope ?? null,
                        goalDraft.scanner_type === 'experiment'
                    ),
                })
                // Loads the experiment so the editor shows its name and variants, the same way it
                // does for a scanner started from the experiment itself.
                actions.rebuildExperimentContext()
                actions.setGoalDraftBaseline(values.scanner)
            },

            draftScannerFromGoalFailure: ({ errorObject }) => {
                lemonToast.error(errorObject?.detail ?? "Couldn't draft a scanner. Try again in a moment.")
                // The draft moved to the overview skeleton on request; with no draft to show,
                // send the user back to the questions, dropping the empty overview from history when it was pushed.
                if (router.values.location.pathname.endsWith(urls.replayVisionScannerOverview('new'))) {
                    if (router.values.lastMethod === 'PUSH') {
                        window.history.back()
                    } else {
                        router.actions.replace(urls.replayVisionScannerGoal('new'))
                    }
                }
            },

            setScannerValue: () => {
                persistDraft()
            },
            setScannerValues: () => {
                persistDraft()
            },
            setGoalDraftBaseline: () => {
                persistDraft()
            },
            startFromScratch: () => {
                // Counterpart of the AI capture, so the creation funnel can split by path.
                posthog.capture('replay_vision_scanner_creation_started', {
                    creation_method: 'scratch',
                    template_key: null,
                    entry_point: values.entryPoint,
                })
                clearScannerDraft()
                actions.setScannerDraftSavedAt(null)
                // An experiment prefill (targeted query, scoped name) has to survive the reset, so
                // re-apply it when the wizard was entered from an experiment.
                const base = newScanner(teamLogic.values.currentTeam?.name)
                const context = values.linkedExperimentContext
                if (values.experimentContext && !context) {
                    actions.setExperimentContext(null)
                }
                actions.resetScanner(
                    context ? prefillScannerForExperiment(base, context, experimentPrefillMode()) : base
                )
            },
            discardScannerDraft: () => {
                // Storage holds one draft, and it belongs to the new-scanner wizard.
                if (props.id === 'new') {
                    clearScannerDraft()
                    actions.setScannerDraftSavedAt(null)
                }
            },
            scannerSaved: () => {
                if (props.id === 'new') {
                    clearScannerDraft()
                    actions.setScannerDraftSavedAt(null)
                }
            },
        }
    }),

    afterMount(({ actions, props, cache }) => {
        cache.draftTouched = false
        if (props.id === 'new') {
            actions.loadScanner()
        }
    }),

    beforeUnmount(({ values, props, cache }) => {
        if (props.id === 'new' && cache.draftTouched && values.scannerDraftSavedAt !== null) {
            // Back to the step the last edit was on, not always the first one — returning to details
            // after editing recordings or budget reads as having lost those steps, even though the
            // values were restored. The goal step holds no edits, so it falls through to details.
            const step = cache.lastEditedStep
            const resumeUrl = scannerStepUrl(step && step !== 'goal' ? step : 'details', 'new')
            lemonToast.info('Draft saved', {
                button: {
                    label: 'Resume',
                    action: () => router.actions.push(resumeUrl),
                    dataAttr: 'vision-draft-resume-toast',
                },
            })
        }
    }),
])
