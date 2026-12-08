import { useValues } from 'kea'

import { IconFlask } from '@posthog/icons'
import { LemonTag } from '@posthog/lemon-ui'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import {
    redactedScopeSummary,
    scannerExperimentScope,
    scannerScopeEnabled,
    scopeVariantsLabel,
} from '../experimentTargeting'
import { replayScannerLogic } from '../replayScannerLogic'

export interface ExperimentScopeFilterProps {
    scannerId: string
}

/**
 * The experiment an experiment scanner watches, shown as the first condition of its recording filters.
 * The backend applies it at scan time, so it is not a filter the user can edit here.
 */
export function ExperimentScopeFilter({ scannerId }: ExperimentScopeFilterProps): JSX.Element | null {
    const { scanner, originalScanner, experimentContext } = useValues(replayScannerLogic({ id: scannerId }))
    // Read off the scope, not the type: a scanner carrying its experiment in the `scope` column
    // keeps an answer format of its own, and gating on the type hides this banner for every one
    // of them. `scannerExperimentScope` reads whichever store holds it.
    // Same precedence the estimate uses, so the card and the forecast never disagree mid-edit.
    const scope = scannerExperimentScope(scanner, scannerScopeEnabled())
    // The API redacts `scope` to null for a reader who cannot open the experiment, and sends
    // `scope_summary` in its place. Returning null on a missing scope would hide the banner from
    // exactly that reader, leaving the narrowed counts below with nothing to explain them.
    if (!scope) {
        // The saved row, not the form: the API computes the summary for the stored scope and
        // nothing recomputes it as the form changes. `redactedScopeSummary` keeps that to a scope
        // this reader may not open, so clearing the targeting does not keep claiming an experiment.
        return redactedScopeSummary(originalScanner) ? <RedactedScope /> : null
    }
    const experiment = experimentContext?.experiment.id === scope.experimentId ? experimentContext.experiment : null

    return (
        <div
            className="space-y-1.5 rounded border border-accent bg-accent-highlight-secondary p-3"
            data-attr="vision-experiment-scope-filter"
        >
            <div className="flex flex-wrap items-center gap-2">
                <IconFlask className="shrink-0 text-lg text-accent" />
                <span className="text-sm font-semibold">
                    People exposed to{' '}
                    {experiment ? (
                        <Link to={urls.experiment(scope.experimentId)}>{experiment.name}</Link>
                    ) : (
                        'this experiment'
                    )}
                </span>
                <LemonTag type="highlight">{scopeVariantsLabel(scope, 'every variant')}</LemonTag>
                <LemonTag type="muted">Always applied</LemonTag>
            </div>
            <div className="text-xs text-muted">
                This includes every session they have after their first exposure until the experiment ends, even
                sessions that never reach the part of the product the experiment changes. To scan only sessions that
                visit a certain page or flow, add a filter below, for example{' '}
                <strong className="text-default">Visited page</strong>.
            </div>
        </div>
    )
}

/**
 * The same banner for a reader who cannot open the targeted experiment. The API withholds the
 * experiment's name and variant count from them, so this says only that one narrows the scanner.
 */
function RedactedScope(): JSX.Element {
    return (
        <div
            className="space-y-1.5 rounded border border-accent bg-accent-highlight-secondary p-3"
            data-attr="vision-experiment-scope-filter-redacted"
        >
            <div className="flex flex-wrap items-center gap-2">
                <IconFlask className="shrink-0 text-lg text-accent" />
                <span className="text-sm font-semibold">People exposed to an experiment</span>
                <LemonTag type="muted">Always applied</LemonTag>
            </div>
            <div className="text-xs text-muted">
                This scanner watches one experiment's participants, so it sees fewer sessions than the filters below
                imply. Ask someone with access to the experiment for its name and variants.
            </div>
        </div>
    )
}
