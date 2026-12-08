import { useActions, useMountedLogic, useValues } from 'kea'

import { LemonBanner, LemonCard, LemonSelect, LemonTag } from '@posthog/lemon-ui'

import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { TestAccountFilterSwitch } from 'lib/components/TestAccountFiltersSwitch'
import UniversalFilters from 'lib/components/UniversalFilters/UniversalFilters'
import { universalFiltersLogic } from 'lib/components/UniversalFilters/universalFiltersLogic'
import { isUniversalGroupFilterLike } from 'lib/components/UniversalFilters/utils'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonDialog, LemonDialogProps } from 'lib/lemon-ui/LemonDialog'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel'
import { Link } from 'lib/lemon-ui/Link'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { DurationFilter } from 'scenes/session-recordings/filters/DurationFilter'
import {
    deriveOperand,
    recordingsQueryToUniversalFilters,
} from 'scenes/session-recordings/filters/recordingsQueryConversions'
import { RecordingsUniversalFilterAddFilterPopover } from 'scenes/session-recordings/filters/RecordingsUniversalFiltersEmbed'
import { defaultRecordingDurationFilter } from 'scenes/session-recordings/playlist/sessionRecordingsPlaylistLogic'
import { Settings } from 'scenes/settings/Settings'
import { urls } from 'scenes/urls'

import { groupsModel } from '~/models/groupsModel'
import { AndOrFilterSelect } from '~/queries/nodes/InsightViz/PropertyGroupFilters/AndOrFilterSelect'
import { RecordingsQuery } from '~/queries/schema/schema-general'
import { PropertyFilterType, RecordingUniversalFilters, UniversalFiltersGroup } from '~/types'

import { getExperimentVariants } from 'products/experiments/frontend/utils'

import { clampDurationFilter, durationFilterError, MAX_ACTIVE_LABEL } from '../durationBounds'
import { watchesAnExperiment } from '../experimentTargeting'
import { replayScannerLogic } from '../replayScannerLogic'
import { scannerEstimateLogic } from '../scannerEstimateLogic'
import { overlayEditorFilters } from '../scannerQueryFilters'
import { scannerSavedFilterLogic } from '../scannerSavedFilterLogic'
import type { ReplayScanner } from '../types'
import { ExperimentScopeFilter } from './ExperimentScopeFilter'
import { ScannerScopeField } from './ScannerScopeField'

// The wizard holds an unsaved draft, so sending someone to the settings scene to define their test
// account filters drops them out of the flow they were told to fix. Configure them in place instead.
// Exported so the story can snapshot the exact dialog the wizard opens.
export function testAccountFilterSettingsDialogProps(): LemonDialogProps {
    return {
        title: 'Filter out internal and test users',
        width: '40rem',
        content: (
            <Settings
                logicKey="replay-vision-internal-user-filtering"
                sectionId="environment-customization"
                settingId="internal-user-filtering"
                hideSections
                handleLocally
            />
        ),
        primaryButton: { children: 'Done' },
    }
}

function openTestAccountFilterSettings(): void {
    LemonDialog.open(testAccountFilterSettingsDialogProps())
}

// Mirrors the recordings list taxonomy, including suggested filters so the search bar surfaces them.
// Group properties are appended per-project from groupsModel (see scannerFilterTypes below).
const SCANNER_BASE_FILTER_TYPES: TaxonomicFilterGroupType[] = [
    TaxonomicFilterGroupType.SuggestedFilters,
    TaxonomicFilterGroupType.ReplaySavedFilters,
    TaxonomicFilterGroupType.Replay,
    TaxonomicFilterGroupType.Events,
    TaxonomicFilterGroupType.EventProperties,
    TaxonomicFilterGroupType.Actions,
    TaxonomicFilterGroupType.Cohorts,
    TaxonomicFilterGroupType.EventFeatureFlags,
    TaxonomicFilterGroupType.PersonProperties,
    TaxonomicFilterGroupType.SessionProperties,
]

// True when any leaf in the group is an event *property* filter (type 'event'), not an event entity or person property.
// Used to surface a hint, since a key present on both the event and the person (e.g. a plan tier) matches nothing as an
// event property when it's only ever set on the person.
function groupHasEventProperty(group: UniversalFiltersGroup): boolean {
    return group.values.some((value) =>
        isUniversalGroupFilterLike(value)
            ? groupHasEventProperty(value)
            : 'type' in value && value.type === PropertyFilterType.Event
    )
}

// True when the group holds no leaf filter at any depth. The stored shape is an outer group wrapping one inner
// group (see recordingsQueryToUniversalFilters), so an unfiltered scanner still arrives as a non-empty `values`.
export function groupHasNoFilters(group: UniversalFiltersGroup): boolean {
    return group.values.every((value) => isUniversalGroupFilterLike(value) && groupHasNoFilters(value))
}

// Renders the bound universal-filter group's values; adding is handled by the search bar above, not an inline button.
function ScannerFilterGroup(): JSX.Element {
    const { filterGroup } = useValues(universalFiltersLogic)
    const { replaceGroupValue, removeGroupValue } = useActions(universalFiltersLogic)
    const allowEntityNegation = useFeatureFlag('REPLAY_NEGATIVE_EVENT_FILTERS')

    return (
        <div className="flex flex-wrap items-center gap-2">
            {filterGroup.values.map((filterOrGroup, index) =>
                isUniversalGroupFilterLike(filterOrGroup) ? (
                    <UniversalFilters.Group key={index} index={index} group={filterOrGroup}>
                        <ScannerFilterGroup />
                    </UniversalFilters.Group>
                ) : (
                    <UniversalFilters.Value
                        key={index}
                        index={index}
                        filter={filterOrGroup}
                        onRemove={() => removeGroupValue(index)}
                        onChange={(value) => replaceGroupValue(index, value)}
                        allowEntityNegation={allowEntityNegation}
                    />
                )
            )}
        </div>
    )
}

/**
 * Whether the legacy targeting card owns this scanner's experiment.
 *
 * `save()` mirrors a scope onto every legacy-targeted row, so a scope alone cannot stand for
 * "the scope field owns this": with the flag off that field does not render, and hiding here too
 * would leave no targeting UI at all.
 */
export function showsLegacyTargetingCard(scanner: ReplayScanner, scannerScope: boolean): boolean {
    if (scanner.scanner_type === 'experiment') {
        return false
    }
    // Nothing in the older column to clear, and the API refuses removing a stored scope, so
    // "Remove targeting" could not do what it offers.
    if (scanner.scope && !scanner.experiment_targeting) {
        return false
    }
    return !(scannerScope && scanner.scope)
}

// Legacy experiment targeting on other scanner types. The backend derives the population from
// exposure data at scan time, so there is no filter in the card below to hand-edit. It is read-only:
// the API refuses a new target but accepts a clear. The experiment type shows its experiment inside
// the filters card instead.
function ExperimentTargeting({ scannerId }: { scannerId: string }): JSX.Element | null {
    const { scanner, experimentContext } = useValues(replayScannerLogic({ id: scannerId }))
    const { setExperimentVariant, detachExperimentContext } = useActions(replayScannerLogic({ id: scannerId }))
    // Until experiment scanners ship, legacy targeting keeps its variant picker.
    const experimentScanners = useFeatureFlag('VISION_EXPERIMENT_SCANNER')
    const scannerScope = useFeatureFlag('VISION_SCANNER_SCOPE')

    if (!experimentContext || !scanner || !showsLegacyTargetingCard(scanner, scannerScope)) {
        return null
    }
    const { experiment, variantKey } = experimentContext
    const experimentLink = <Link to={urls.experiment(experiment.id)}>{experiment.name}</Link>

    if (!experimentScanners) {
        // A null value targets every variant; each experiment variant is a single-select option.
        const variantOptions: { value: string | null; label: string }[] = [
            { value: null, label: 'All variants' },
            ...getExperimentVariants(experiment).map((variant) => ({ value: variant.key, label: variant.key })),
        ]
        return (
            <LemonCard hoverEffect={false} className="p-3 space-y-3" data-attr="vision-experiment-targeting">
                <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 flex-1 space-y-1">
                        <LemonLabel>Experiment targeting</LemonLabel>
                        <div className="text-xs text-muted">
                            This scanner watches sessions of people exposed to {experimentLink}. Pick a variant to
                            narrow it, or watch every variant. Filters you add yourself are kept.
                        </div>
                    </div>
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        onClick={() => detachExperimentContext()}
                        tooltip="Stop limiting this scanner to people exposed to this experiment. Filters you added yourself are kept."
                        data-attr="vision-experiment-targeting-detach"
                    >
                        Remove targeting
                    </LemonButton>
                </div>
                <div className="max-w-160">
                    <LemonSelect
                        value={variantKey}
                        onChange={(key) => setExperimentVariant(key)}
                        options={variantOptions}
                        data-attr="vision-experiment-targeting-variants"
                    />
                </div>
            </LemonCard>
        )
    }

    return (
        <LemonCard hoverEffect={false} className="p-3" data-attr="vision-experiment-targeting">
            <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0 flex-1 space-y-1">
                    <LemonLabel>Experiment targeting</LemonLabel>
                    <div className="text-xs text-muted">
                        This scanner watches sessions of people exposed to {experimentLink}
                        <span>{variantKey ? ` in ${variantKey}` : ', every variant'}</span>. To compare variants, create
                        an experiment scanner.
                    </div>
                </div>
                <LemonButton
                    size="xsmall"
                    type="secondary"
                    onClick={() => detachExperimentContext()}
                    tooltip="Stop limiting this scanner to people exposed to this experiment. Filters you added yourself are kept."
                    data-attr="vision-experiment-targeting-detach"
                >
                    Remove targeting
                </LemonButton>
            </div>
        </LemonCard>
    )
}

export function ScannerTriggers({ scannerId }: { scannerId: string }): JSX.Element {
    const { scanner, originalScanner } = useValues(replayScannerLogic({ id: scannerId }))
    const scannerScope = useFeatureFlag('VISION_SCANNER_SCOPE')
    const { scannerEstimate, scannerEstimateLoading } = useValues(scannerEstimateLogic({ id: scannerId }))
    const { groupsTaxonomicTypes } = useValues(groupsModel)
    useMountedLogic(scannerSavedFilterLogic({ scannerId }))
    const scannerFilterTypes = [...SCANNER_BASE_FILTER_TYPES, ...groupsTaxonomicTypes]
    // Waits for the in-flight estimate so an edit can't report on the previous filters.
    const noMatchWindowDays =
        !scannerEstimateLoading && scannerEstimate?.matched_sessions_in_window === 0
            ? scannerEstimate.window_days
            : null

    if (!scanner) {
        return <div className="text-muted">Loading…</div>
    }
    // The experiment already limits the scan to exposed people, so a scanner without filters of its own
    // does not scan every recording. `watchesAnExperiment` counts the redacted case too: a reader
    // denied the experiment gets no scope, and warning them of an unfiltered scan would contradict
    // the banner above that says an experiment narrows it.
    const experimentScoped = watchesAnExperiment(scanner, originalScanner)

    return (
        <div className="space-y-6">
            {/* Scope is targeting, so it reads above the filters that narrow it further. */}
            {scannerScope && scanner.scanner_type !== 'experiment' ? <ScannerScopeField scannerId={scannerId} /> : null}
            <ExperimentTargeting scannerId={scannerId} />
            <LemonField name="query">
                {({ value, onChange }) => {
                    const query = value as RecordingsQuery | null
                    const universal = recordingsQueryToUniversalFilters(query)
                    const applyUniversal = (next: RecordingUniversalFilters): void => {
                        onChange(overlayEditorFilters(query, next))
                    }
                    const durationFilter = clampDurationFilter(universal.duration[0] ?? defaultRecordingDurationFilter)
                    const durationError = durationFilterError(durationFilter)
                    return (
                        <LemonCard hoverEffect={false} className="p-3 space-y-3">
                            <div className="flex flex-wrap items-start justify-between gap-2">
                                <div className="space-y-1">
                                    <LemonLabel>Recording filters</LemonLabel>
                                    <div className="text-xs text-muted">
                                        Filter by event, action, person, session, or cohort, or start from a saved
                                        filter.
                                    </div>
                                </div>
                                <TestAccountFilterSwitch
                                    size="xsmall"
                                    checked={universal.filter_test_accounts ?? false}
                                    onChange={(checked) =>
                                        applyUniversal({ ...universal, filter_test_accounts: checked })
                                    }
                                    onConfigure={openTestAccountFilterSettings}
                                />
                            </div>
                            <ExperimentScopeFilter scannerId={scannerId} />
                            {/* -ml-2 cancels AndOrFilterSelect's built-in prefix indent so "Match" left-aligns with the rest. */}
                            <div className="-ml-2">
                                <AndOrFilterSelect
                                    value={deriveOperand(universal.filter_group)}
                                    onChange={(type) => {
                                        if (type === deriveOperand(universal.filter_group)) {
                                            return
                                        }
                                        let values = universal.filter_group.values
                                        // With a single nested group, the effective operand lives on that child.
                                        if (values.length === 1) {
                                            const group = values[0] as UniversalFiltersGroup
                                            values = [{ ...group, type }]
                                        }
                                        applyUniversal({ ...universal, filter_group: { type, values } })
                                    }}
                                    topLevelFilter
                                    suffix={['filter', 'filters']}
                                    size="small"
                                />
                            </div>
                            {noMatchWindowDays !== null ? (
                                <LemonBanner type="warning">
                                    <span className="text-xs">
                                        No recordings from the last {noMatchWindowDays} days match these conditions, so
                                        this scanner has nothing to scan. Widen the filters.
                                    </span>
                                </LemonBanner>
                            ) : (
                                !experimentScoped &&
                                groupHasNoFilters(universal.filter_group) && (
                                    <LemonBanner type="warning">
                                        <span className="text-xs">
                                            No recording filters set. Your prompt describes what to look for, but it
                                            doesn't limit which recordings get scanned, so this scanner spends credits
                                            scanning recordings that aren't relevant to your prompt. Add a filter to
                                            narrow it down.
                                        </span>
                                    </LemonBanner>
                                )
                            )}
                            {groupHasEventProperty(universal.filter_group) && (
                                <LemonBanner type="info" dismissKey="replay-vision-event-vs-person-property-hint">
                                    <span className="text-xs">
                                        Some attributes are stored on the person, not the event. If an event property
                                        filter returns no recordings, try the same attribute under Person properties.
                                    </span>
                                </LemonBanner>
                            )}
                            <UniversalFilters
                                rootKey={`replay-scanner-${scanner.id}`}
                                group={universal.filter_group}
                                taxonomicGroupTypes={scannerFilterTypes}
                                onChange={(filterGroup) => applyUniversal({ ...universal, filter_group: filterGroup })}
                            >
                                {universal.filter_group.values.length > 0 &&
                                    isUniversalGroupFilterLike(universal.filter_group.values[0]) && (
                                        <UniversalFilters
                                            rootKey={`replay-scanner-${scanner.id}.nested`}
                                            group={universal.filter_group.values[0]}
                                            taxonomicGroupTypes={scannerFilterTypes}
                                            onChange={(nestedGroup) =>
                                                applyUniversal({
                                                    ...universal,
                                                    filter_group: {
                                                        ...universal.filter_group,
                                                        values: [
                                                            nestedGroup,
                                                            ...universal.filter_group.values.slice(1),
                                                        ],
                                                    },
                                                })
                                            }
                                        >
                                            <RecordingsUniversalFilterAddFilterPopover
                                                taxonomicGroupTypes={scannerFilterTypes}
                                            />
                                        </UniversalFilters>
                                    )}
                                <ScannerFilterGroup />
                                <div className="space-y-1">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <span className="font-medium">Duration</span>
                                        <DurationFilter
                                            recordingDurationFilter={durationFilter}
                                            durationTypeFilter={durationFilter.key}
                                            pageKey={`replay-scanner-${scanner.id}`}
                                            size="small"
                                            onChange={(recordingDurationFilter, durationType) =>
                                                applyUniversal({
                                                    ...universal,
                                                    duration: [
                                                        clampDurationFilter({
                                                            ...recordingDurationFilter,
                                                            key: durationType,
                                                        }),
                                                    ],
                                                })
                                            }
                                        />
                                        <Tooltip title="Recordings with more than 1 hour of active interaction take too long to analyze well, so Vision always skips them. This limit can't be changed.">
                                            <LemonTag type="muted" className="cursor-default">
                                                Max {MAX_ACTIVE_LABEL} active time
                                            </LemonTag>
                                        </Tooltip>
                                    </div>
                                    {durationError ? (
                                        <div className="text-danger text-xs">{durationError}</div>
                                    ) : (
                                        <div className="text-xs text-muted">
                                            Vision only scans recordings up to {MAX_ACTIVE_LABEL} of active time. Longer
                                            sessions are always skipped.
                                        </div>
                                    )}
                                </div>
                            </UniversalFilters>
                        </LemonCard>
                    )
                }}
            </LemonField>
        </div>
    )
}
