import { useActions, useValues } from 'kea'
import { useMemo, useState } from 'react'

import { LemonSegmentedButton, LemonSwitch } from '@posthog/lemon-ui'

import { LemonCard } from 'lib/lemon-ui/LemonCard/LemonCard'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonInputSelect, type LemonInputSelectOption } from 'lib/lemon-ui/LemonInputSelect/LemonInputSelect'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel'
import { Link } from 'lib/lemon-ui/Link'
import { getExperimentVariants } from 'scenes/experiments/utils'
import { urls } from 'scenes/urls'

import { experimentScannerPickerLogic } from '../experimentScannerPickerLogic'
import { replayScannerLogic } from '../replayScannerLogic'

export interface ScannerScopeFieldProps {
    scannerId: string
}

type ScopeKindChoice = 'all' | 'experiment'

/**
 * The experiment is fixed after creation, so the picker locks on edit while the variants stay
 * editable: narrowing or widening them is the one part of a scope the API accepts changing.
 */
export function ScannerScopeField({ scannerId }: ScannerScopeFieldProps): JSX.Element | null {
    const logic = replayScannerLogic({ id: scannerId })
    const { scanner, isNew, experimentContext } = useValues(logic)
    const { setScannerScopeExperiment } = useActions(logic)
    const { experimentOptions, experimentOptionsLoading, search } = useValues(experimentScannerPickerLogic)
    const { ensureOptionsLoaded, setSearch } = useActions(experimentScannerPickerLogic)

    const scope = scanner?.scope ?? null
    const experimentId = scope?.kind === 'experiment' ? (scope.experiment_id ?? null) : null
    // Local, because the picker has to appear before an experiment is picked; the saved scope is
    // still the only source of truth.
    const [scopeKindChoice, setScopeKindChoice] = useState<ScopeKindChoice>(experimentId ? 'experiment' : 'all')
    const showsExperiment = scopeKindChoice === 'experiment' || !!experimentId
    const experiment = experimentContext?.experiment.id === experimentId ? experimentContext.experiment : null

    const experimentSelectOptions = useMemo((): LemonInputSelectOption[] => {
        const options = experimentOptions.map((option) => ({ key: String(option.id), label: option.name }))
        if (experiment && !options.some((option) => option.key === String(experiment.id))) {
            options.unshift({ key: String(experiment.id), label: experiment.name })
        }
        return options
    }, [experimentOptions, experiment])

    if (!scanner) {
        return null
    }

    const variantOptions = getExperimentVariants(experiment).map((variant) => ({
        key: variant.key,
        label: variant.key,
    }))

    return (
        <LemonCard hoverEffect={false} className="p-3 space-y-3" data-attr="vision-scanner-scope-card">
            <div className="space-y-1">
                <LemonLabel>Which sessions to watch</LemonLabel>
                <LemonSegmentedButton
                    size="small"
                    value={showsExperiment ? 'experiment' : 'all'}
                    onChange={(value) => {
                        if (value === 'all') {
                            setScannerScopeExperiment(null)
                        }
                        setScopeKindChoice(value as ScopeKindChoice)
                    }}
                    options={[
                        { value: 'all', label: 'All sessions' },
                        { value: 'experiment', label: 'An experiment' },
                    ]}
                    disabledReason={
                        isNew || !experimentId
                            ? undefined
                            : 'The experiment is fixed after creation. Create a new scanner to watch another experiment.'
                    }
                    data-attr="vision-scanner-scope-kind"
                />
                <div className="text-xs text-muted">
                    You can narrow this further with filters on the Recordings step.
                </div>
            </div>
            {showsExperiment ? (
                <LemonField
                    name="scope.experiment_id"
                    label="Experiment"
                    help={
                        experiment ? (
                            <>
                                Watches sessions of people exposed to{' '}
                                <Link to={urls.experiment(experiment.id)}>{experiment.name}</Link>. Each result gets the
                                person's variant from exposure data. Experiments that aggregate by group aren't listed.
                            </>
                        ) : (
                            "Each result gets the person's variant from exposure data. Experiments that aggregate by group aren't listed."
                        )
                    }
                >
                    {() => (
                        <LemonInputSelect
                            mode="single"
                            placeholder="Select a running experiment"
                            loading={experimentOptionsLoading}
                            disabled={!isNew && !!experimentId}
                            disabledReason={
                                isNew || !experimentId
                                    ? undefined
                                    : 'The experiment is fixed after creation. Create a new scanner to watch another experiment.'
                            }
                            disableFiltering
                            value={experimentId ? [String(experimentId)] : []}
                            options={experimentSelectOptions}
                            emptyStateComponent={
                                <p className="text-secondary italic p-1">
                                    {search ? `No running experiments match "${search}"` : 'No running experiments'}
                                </p>
                            }
                            onFocus={() => ensureOptionsLoaded()}
                            onInputChange={(text) => setSearch(text)}
                            onChange={(values) =>
                                setScannerScopeExperiment(values.length > 0 ? Number(values[0]) : null)
                            }
                            data-attr="vision-scanner-scope-experiment"
                        />
                    )}
                </LemonField>
            ) : null}
            {experimentId ? (
                <>
                    <LemonField
                        name="scope.variants"
                        label="Variants"
                        help="Leave empty to watch every variant the experiment has now."
                    >
                        {({ value, onChange }) => (
                            <LemonInputSelect
                                mode="multiple"
                                placeholder="All variants"
                                disabledReason={experiment ? undefined : 'Select an experiment first'}
                                value={(value as string[] | null) ?? []}
                                onChange={(keys) => onChange(keys.length > 0 ? keys : null)}
                                options={variantOptions}
                                data-attr="vision-scanner-scope-variants"
                            />
                        )}
                    </LemonField>
                    <LemonField name="scope.balance">
                        {({ value, onChange }) => (
                            <div className="flex items-center gap-2">
                                <LemonSwitch
                                    checked={value !== false}
                                    onChange={onChange}
                                    data-attr="vision-scanner-scope-balance"
                                />
                                <div>
                                    <div className="text-sm font-medium">Sample variants evenly</div>
                                    <div className="text-xs text-muted">
                                        Each variant gets enough sessions, even with an uneven split. Turn off to follow
                                        traffic.
                                    </div>
                                </div>
                            </div>
                        )}
                    </LemonField>
                </>
            ) : null}
        </LemonCard>
    )
}
