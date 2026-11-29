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
} from 'kea'
import type { DeepPartial, FieldName } from 'kea-forms/lib'
import { router } from 'kea-router'
import posthog from 'posthog-js'

import api from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { objectsEqual } from 'lib/utils/objects'
import { organizationLogic } from 'scenes/organizationLogic'
import { teamLogic } from 'scenes/teamLogic'

import { NodeKind, type RecordingsQuery } from '~/queries/schema/schema-general'

import type { ScannerCreationMethodEnumApi, VisionQuotaApi } from '../generated/api.schemas'
import type { ScannerTypeEnumApi } from '../generated/api.schemas'
import { visionQuotaLogic } from '../logics/visionQuotaLogic'
import { freeCreditsLeft } from '../utils/quotaProjection'
import {
    ExperimentScannerContext,
    parseExperimentScannerParams,
    prefillScannerForExperiment,
    reconcileVariantKey,
} from './experimentTargeting'
import { newScanner } from './newScanner'
import { ReplayScannerLogicProps, omitStamps, replayScannerLogic } from './replayScannerLogic'
import { clearScannerDraft, readScannerDraft, writeScannerDraft } from './scannerDraft'
import { scannerEditorSceneLogic, scannerStepUrl } from './scannerEditorSceneLogic'
import { consumeScannerGoalDraftIntent, consumeScannerHandoffIntent } from './scannerHandoffIntent'
import { defaultScannerName } from './types'
import type { ScannerFormValues } from './types'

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
    creationMethod: ScannerCreationMethodEnumApi // replayScannerLogic
    entryPoint: string | null // replayScannerLogic
    goalBudgetInput: number | null // replayScannerLogic
    goalDraftBaseline: ScannerFormValues | null // replayScannerLogic
    goalDraftLoading: boolean // replayScannerLogic
    goalSpendMode: GoalSpendMode // replayScannerLogic
    linkedExperimentContext: ExperimentScannerContext | null // replayScannerLogic
    originalScanner: ScannerFormValues | null // replayScannerLogic
    scanner: ScannerFormValues // replayScannerLogic
    scannerDraftSavedAt: number | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerWizardLogicActions {
    discardScannerDraft: () => {
        value: true
    } // replayScannerLogic
    draftScannerFromGoal: (request: GoalDraftRequest) => {
        request: GoalDraftRequest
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
    scannerSaved: (scanner: ScannerFormValues) => {
        scanner: ScannerFormValues
    } // replayScannerLogic
    setCreationMethod: (creationMethod: ScannerCreationMethodEnumApi) => {
        creationMethod: ScannerCreationMethodEnumApi
    } // replayScannerLogic
    setEntryPoint: (entryPoint: string | null) => {
        entryPoint: string | null
    } // replayScannerLogic
    setExperimentContext: (context: ExperimentScannerContext | null) => {
        context: ExperimentScannerContext | null
    } // replayScannerLogic
    setGoalBudgetInput: (budget: number | null) => {
        budget: number | null
    } // replayScannerLogic
    setGoalDraftBaseline: (baseline: ScannerFormValues | null) => {
        baseline: ScannerFormValues | null
    } // replayScannerLogic
    setGoalDraftInput: (goal: string) => {
        goal: string
    } // replayScannerLogic
    setGoalDraftQuery: (query: RecordingsQuery | null) => {
        query: RecordingsQuery | null
    } // replayScannerLogic
    setGoalSpendMode: (mode: GoalSpendMode) => {
        mode: GoalSpendMode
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
    startFromScratch: () => {
        value: true
    } // replayScannerLogic
    setScannerDraftSavedAt: (savedAt: number | null) => {
        savedAt: number | null
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface scannerWizardLogicMeta {
    key: string
}

export type scannerWizardLogicType = MakeLogicType<
    scannerWizardLogicValues,
    scannerWizardLogicActions,
    ReplayScannerLogicProps,
    scannerWizardLogicMeta
>

export const scannerWizardLogic: LogicWrapper<scannerWizardLogicType> = kea<scannerWizardLogicType>([
    path(['products', 'replay_vision', 'frontend', 'replay_scanners', 'scannerWizardLogic']),
    props({} as ReplayScannerLogicProps),
    key((props) => props.id),
    connect((props: ReplayScannerLogicProps) => ({
        values: [
            replayScannerLogic(props),
            [
                'scanner',
                'originalScanner',
                'linkedExperimentContext',
                'creationMethod',
                'entryPoint',
                'goalDraftBaseline',
                'goalDraftLoading',
                'goalSpendMode',
                'goalBudgetInput',
            ],
        ],
        actions: [
            replayScannerLogic(props),
            [
                'loadScanner',
                'loadScannerSuccess',
                'setScannerValue',
                'setScannerValues',
                'setScannerType',
                'setExperimentContext',
                'linkExperimentContext',
                'rebuildExperimentContext',
                'discardScannerDraft',
                'scannerSaved',
                'startFromScratch',
                'setEntryPoint',
                'setCreationMethod',
                'setGoalDraftBaseline',
                'setGoalDraftInput',
                'setGoalDraftQuery',
                'setGoalSpendMode',
                'setGoalBudgetInput',
                'draftScannerFromGoal',
            ],
        ],
    })),

    actions({
        setScannerDraftSavedAt: (savedAt: number | null) => ({ savedAt }),
    }),

    reducers({
        scannerDraftSavedAt: [
            null as number | null,
            {
                setScannerDraftSavedAt: (_, { savedAt }) => savedAt,
            },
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
                        const prefilled = prefillScannerForExperiment(
                            experimentBase,
                            context,
                            experimentScannersEnabled()
                        )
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
                clearScannerDraft()
                actions.setScannerDraftSavedAt(null)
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
