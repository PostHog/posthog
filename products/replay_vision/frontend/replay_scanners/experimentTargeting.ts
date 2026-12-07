import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { objectsEqual } from 'lib/utils/objects'

import { NodeKind, type RecordingsQuery } from '~/queries/schema/schema-general'
import { Experiment } from '~/types'

import { resolveFilterTestAccounts } from 'products/experiments/frontend/exposureContract'
import { getExperimentVariants } from 'products/experiments/frontend/utils'
import type {
    ScannerExperimentScopeApi,
    ScannerExperimentTargetingApi,
} from 'products/replay_vision/frontend/generated/api.schemas'

import type { ExperimentScannerConfig, ReplayScanner } from './types'

/** Under this flag the scope field is the only editor of a scanner's experiment targeting. */
export function scannerScopeEnabled(): boolean {
    return !!featureFlagLogic.values.featureFlags[FEATURE_FLAGS.VISION_SCANNER_SCOPE]
}

/**
 * Experiment context a scanner is being created or edited against. Held by replayScannerLogic so
 * the editor can name the experiment and offer its variants. A null `variantKey` means every
 * variant of the experiment.
 */
export interface ExperimentScannerContext {
    experiment: Experiment
    variantKey: string | null
}

export interface ExperimentScannerParams {
    experimentId: number
    variantKey: string | null
}

/** Builds the search params an entry point appends to a new-scanner wizard URL. */
export function experimentScannerParams(params: ExperimentScannerParams): Record<string, string> {
    const result: Record<string, string> = { experiment: String(params.experimentId) }
    if (params.variantKey) {
        result.variant = params.variantKey
    }
    return result
}

/** Reads the experiment context params off a wizard URL. Null when the URL carries none. */
export function parseExperimentScannerParams(searchParams: Record<string, any>): ExperimentScannerParams | null {
    const experimentRaw = searchParams.experiment
    // kea-router coerces `?experiment=true` to boolean `true`, and `Number(true)` is 1, which would
    // pass the check below and silently prefill experiment 1. Only a string or number is a real id.
    if (typeof experimentRaw !== 'string' && typeof experimentRaw !== 'number') {
        return null
    }
    const experimentId = Number(experimentRaw)
    if (!Number.isInteger(experimentId) || experimentId <= 0) {
        return null
    }
    // kea-router coerces `?variant=1` to the number 1, so stringify.
    const variantRaw = searchParams.variant
    const variantKey =
        typeof variantRaw === 'string' || typeof variantRaw === 'number' ? String(variantRaw).trim() || null : null
    return { experimentId, variantKey }
}

export interface ScannerExperimentScope {
    experimentId: number
    /** Null watches every variant. */
    variants: string[] | null
}

/**
 * The experiment a scanner watches, from whichever store holds it: the experiment type's
 * `scanner_config`, then an edited `scope`, then the legacy `experiment_targeting` column, then a
 * mirrored `scope`.
 */
/**
 * Whether the scanner samples every variant to about the same size, which makes its counts follow
 * sampling rather than traffic.
 *
 * Reads whichever store holds the setting: a scope puts any answer format on an experiment, so the
 * type alone would report balancing for a scoped scanner that does not do it.
 */
export function scannerBalancesVariants(scanner: ReplayScanner | null | undefined): boolean {
    if (!scanner) {
        return true
    }
    const watched = scannerExperimentScope(scanner, true)
    // One arm has nothing to spread a budget across, so the sampler skips it too.
    if (watched?.variants?.length === 1) {
        return false
    }
    // Scope first, as the sampler reads it: a scope written against the experiment type carries
    // the setting the config no longer holds.
    if (scanner.scope?.kind === 'experiment') {
        return scanner.scope.balance !== false
    }
    if (scanner.scanner_type === 'experiment') {
        return scanner.scanner_config.balance_variants !== false
    }
    return true
}

export function scannerExperimentScope(
    scanner: ReplayScanner | null | undefined,
    scopeOwnsTargeting: boolean = false
): ScannerExperimentScope | null {
    if (!scanner) {
        return null
    }
    // The type's own store comes first, the reverse of the backend's order, because this reads a
    // form as often as a saved row and only that store carries what the person has just typed.
    if (scanner.scanner_type === 'experiment') {
        const { experiment_id, variants } = scanner.scanner_config
        if (experiment_id) {
            return { experimentId: experiment_id, variants: variants ?? null }
        }
        // A scope written against this type clears the config's experiment; fall through to it.
    }
    const scope = scanner.scope
    // Under the flag the scope field is the only editor, so the scope carries what the person has
    // just typed and the column is the mirror of what was saved. Reading the column first there
    // would answer with the old variant all through an edit.
    if (scopeOwnsTargeting && scope?.kind === 'experiment' && scope.experiment_id) {
        return { experimentId: scope.experiment_id, variants: scope.variants ?? null }
    }
    const targeting = scanner.experiment_targeting
    if (targeting?.experiment_id) {
        return { experimentId: targeting.experiment_id, variants: targeting.variant ? [targeting.variant] : null }
    }
    // Last, so a row that has only the column answers.
    if (scope?.kind === 'experiment' && scope.experiment_id) {
        return { experimentId: scope.experiment_id, variants: scope.variants ?? null }
    }
    return null
}

/**
 * Whether this scanner watches an experiment, from whichever store holds it.
 *
 * The question most callers mean when they check for the legacy `experiment` type: show the
 * variants tab, offer the variant filter, label the recordings. A scanner carrying its experiment
 * in `scope` keeps an answer format of its own, so the type answers no for it and the surface
 * disappears. Ask this instead.
 *
 * A caller that reads `scanner_config`'s experiment keys still checks the type, because only that
 * type has them.
 *
 * The API redacts `scope` to null for a reader denied the targeted experiment and sends
 * `scope_summary` in its place, so the scope alone answers no for a scanner that does watch one.
 * `saved` carries that summary. `redactedScopeSummary` is what tells redaction apart from an edit
 * that cleared the targeting, whose saved row still reads.
 */
export function watchesAnExperiment(scanner: ReplayScanner | null | undefined, saved?: ReplayScanner | null): boolean {
    return scannerExperimentScope(scanner) !== null || redactedScopeSummary(saved) !== null
}

/**
 * The summary of a scope this reader may not open, or null when none is withheld.
 *
 * Only a saved row the API redacted qualifies: it carries a summary and no targeting this reader
 * can read. An editor who clears the targeting leaves the saved summary behind until the next
 * save, and treating that as redaction would claim an experiment still narrows a scanner that no
 * longer watches one, and would hide the warning that it now scans everything.
 */
export function redactedScopeSummary(saved: ReplayScanner | null | undefined): string | null {
    if (!saved?.scope_summary) {
        return null
    }
    const readable = saved.scope ?? saved.experiment_targeting ?? null
    return readable ? null : saved.scope_summary
}

/** The variants a scope watches, as a short phrase: "test variant", "a, b variants", or the fallback. */
export function scopeVariantsLabel(scope: ScannerExperimentScope, everyVariant: string): string {
    if (!scope.variants?.length) {
        return everyVariant
    }
    return `${scope.variants.join(', ')} ${scope.variants.length === 1 ? 'variant' : 'variants'}`
}

/**
 * The query keys an experiment-scoped scanner takes from its experiment. The population is never
 * one of them: the API derives it from the experiment at scan time, and rejects an exposure filter
 * set here.
 * Every entry point that creates such a scanner reads this, so the test-account default cannot
 * drift between them.
 */
export function experimentScannerQuery(experiment: Experiment): Pick<RecordingsQuery, 'kind' | 'filter_test_accounts'> {
    return {
        kind: NodeKind.RecordingsQuery,
        filter_test_accounts: resolveFilterTestAccounts(experiment.exposure_criteria),
    }
}

/**
 * Keeps the requested variant key only if the loaded experiment actually has it. A URL can carry a
 * stale `?variant=old-key`, which would target a variant that no longer exists; dropping it falls
 * back to all variants (null) rather than persisting an impossible target.
 */
export function reconcileVariantKey(experiment: Experiment, requestedKey: string | null): string | null {
    if (requestedKey === null) {
        return null
    }
    const known = new Set(getExperimentVariants(experiment).map((variant) => variant.key))
    return known.has(requestedKey) ? requestedKey : null
}

/** Scanner name for an experiment-scoped scanner, within the model's 255-char limit. */
export function experimentScannerName(baseName: string, experimentName: string): string {
    const name = baseName ? `${baseName}: ${experimentName}` : experimentName
    return name.slice(0, 255)
}

/**
 * The default focus for an experiment scanner's summaries. The variant keys are deliberately
 * absent: the scan reads each session's variant from exposure data, and a prompt that names them
 * invites the model to guess one instead. The experiment's name and hypothesis are absent too: each
 * scan adds them after an access check, and a saved prompt shows them to anyone who can view the
 * scanner, including people who cannot view the experiment.
 */
export const EXPERIMENT_SCANNER_PROMPT = [
    'Summarize what this participant did after the point where the experiment change would first be visible to them. Ignore anything earlier in the session.',
    "Use the experiment's name and hypothesis, which every scan includes, to work out which part of the product it changes.",
    'If they never reached the part of the product the experiment changes, say so in one sentence.',
    'Otherwise describe how they used it: where they moved on without trouble, where they paused or went back, what they seemed to misread, and any error or dead end they hit.',
].join('\n\n')

/** The experiment type's config for an experiment, with every variant sampled evenly by default. */
export function experimentScannerConfig(
    experiment: Experiment,
    variants: string[] | null,
    prompt: string = EXPERIMENT_SCANNER_PROMPT
): ExperimentScannerConfig {
    return {
        prompt,
        length: 'medium',
        experiment_id: experiment.id as number,
        variants,
        balance_variants: true,
    }
}

export interface ScopeDraft {
    experimentId: number | null
    /** Null or empty means every variant; the stored scope names them all rather than wildcarding. */
    variants: string[] | null
    balance?: boolean
    startOnLaunch?: boolean
}

/**
 * `variants_source` says whether the list was the experiment's full set or a subset someone picked,
 * because the launch receiver extends only the full one when a variant is added later. Comparing
 * against the experiment's own variants is the only place that distinction is knowable.
 */
export function buildExperimentScope(
    draft: ScopeDraft,
    experiment: Experiment | null,
    stored: ScannerExperimentScopeApi | null = null
): ScannerExperimentScopeApi | null {
    if (!draft.experimentId) {
        return null
    }
    const scope: ScannerExperimentScopeApi = { kind: 'experiment', experiment_id: draft.experimentId }
    const all = experiment ? getExperimentVariants(experiment).map((variant) => variant.key) : []
    const picked = draft.variants?.length ? draft.variants : null
    // Recomputing needs the experiment's own variants. Edited before it loads, `all` is empty and
    // every list reads as a subset, so an `all_at_creation` scope would save as `user` and the
    // launch receiver would stop extending it. Unchanged variants keep whatever was stored.
    const keptSource =
        stored?.experiment_id === draft.experimentId && objectsEqual(stored?.variants ?? null, picked)
            ? stored?.variants_source
            : undefined
    if (picked) {
        scope.variants = picked
        const watchesEvery = all.length > 0 && all.every((key) => picked.includes(key))
        scope.variants_source = keptSource ?? (watchesEvery ? 'all_at_creation' : 'user')
    } else if (all.length) {
        // An empty picker means every variant, which the scope has to name: it has no wildcard, and
        // a variant added to the experiment later is not watched until the receiver adds it.
        scope.variants = all
        scope.variants_source = 'all_at_creation'
    }
    if (draft.balance === false) {
        scope.balance = false
    }
    if (draft.startOnLaunch === true) {
        scope.start_on_launch = true
    }
    return scope
}

export function scopeDraftOf(scanner: ReplayScanner | null | undefined): ScopeDraft | null {
    const scope = scanner?.scope
    if (!scope || scope.kind !== 'experiment' || !scope.experiment_id) {
        return null
    }
    return {
        experimentId: scope.experiment_id,
        variants: scope.variants ?? null,
        balance: scope.balance,
        startOnLaunch: scope.start_on_launch,
    }
}

/**
 * Legacy experiment targeting on another scanner type, for teams without the experiment type yet. The
 * backend derives the person-scoped exposure filter from it at scan time.
 */
export function buildExperimentTargeting(context: ExperimentScannerContext): ScannerExperimentTargetingApi {
    return {
        experiment_id: context.experiment.id as number,
        variant: context.variantKey,
    }
}

export type ExperimentPrefillMode = 'scope' | 'experimentType' | 'legacyTargeting'

/**
 * `scope` keeps the scanner's own answer format, because the scope says which sessions it watches
 * and the type says what it answers. The older modes conflated the two.
 */
export function prefillScannerForExperiment(
    scanner: ReplayScanner,
    context: ExperimentScannerContext,
    mode: ExperimentPrefillMode
): ReplayScanner {
    const query = { ...scanner.query, ...experimentScannerQuery(context.experiment) }
    if (mode === 'scope') {
        return {
            ...scanner,
            name: experimentScannerName(scanner.name, context.experiment.name),
            scope: buildExperimentScope(
                {
                    experimentId: context.experiment.id as number,
                    variants: context.variantKey ? [context.variantKey] : null,
                },
                context.experiment
            ),
            experiment_targeting: null,
            query,
        }
    }
    if (mode === 'legacyTargeting') {
        return {
            ...scanner,
            name: experimentScannerName(scanner.name, context.experiment.name),
            experiment_targeting: buildExperimentTargeting(context),
            query,
        }
    }
    return {
        ...scanner,
        name: experimentScannerName(scanner.name, context.experiment.name),
        scanner_type: 'experiment',
        scanner_config: experimentScannerConfig(context.experiment, context.variantKey ? [context.variantKey] : null),
        experiment_targeting: null,
        query,
    }
}
