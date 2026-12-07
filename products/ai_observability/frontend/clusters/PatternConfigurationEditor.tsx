import posthog from 'posthog-js'
import { useState } from 'react'

import { IconChevronRight, IconFlag, IconPlus, IconPuzzle, IconTarget, IconWarning } from '@posthog/icons'
import { LemonButton, LemonInput, LemonSegmentedButton, LemonSwitch, LemonTextArea } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { cn } from 'lib/utils/css-classes'

import { AccessControlLevel, AccessControlResourceType, type AnyPropertyFilter } from '~/types'

import type { ClusteringJobApi } from '../generated/api.schemas'
import type { ClusteringJobInput } from './clusteringJobsLogic'
import { DeletePatternConfigurationButton } from './DeletePatternConfigurationButton'

const templates = [
    {
        name: 'Intent',
        icon: IconTarget,
        description: 'What are users trying to do?',
        focus: 'Describe the task the user wanted to accomplish. Use similar wording for similar requests, even when users phrase them differently.',
    },
    {
        name: 'Outcome',
        icon: IconFlag,
        description: 'Did users get what they needed?',
        focus: 'Describe what the user asked for and what they received. If the available evidence leaves the outcome unclear, say so.',
    },
    {
        name: 'Issues',
        icon: IconWarning,
        description: 'Where did things go wrong?',
        focus: 'Identify the step that went wrong, what happened, and whether the AI recovered. Only name a cause when the evidence supports it.',
    },
    {
        name: 'Capability gaps',
        icon: IconPuzzle,
        description: 'What couldn’t the AI do for users?',
        focus: 'Identify the capability the user needed and what shows it was unavailable. If the request was fulfilled or the evidence is unclear, say so.',
    },
]

export function PatternConfigurationEditor({
    job,
    onSave,
    onCancel,
    saving,
}: {
    job: Partial<ClusteringJobApi>
    onSave: (data: ClusteringJobInput) => void
    onCancel: () => void
    saving: boolean
}): JSX.Element {
    const [choosingTemplate, setChoosingTemplate] = useState(!job.id)
    const [selectedTemplate, setSelectedTemplate] = useState<string>()
    const [focus, setFocus] = useState(job.focus ?? '')
    const [name, setName] = useState(job.name ?? '')
    const [analysisLevel, setAnalysisLevel] = useState<ClusteringJobApi['analysis_level']>(
        job.analysis_level ?? 'trace'
    )
    const [eventFilters, setEventFilters] = useState<AnyPropertyFilter[]>(
        (job.event_filters as AnyPropertyFilter[] | undefined) ?? []
    )
    const [enabled, setEnabled] = useState(job.enabled ?? true)

    function chooseTemplate(template?: (typeof templates)[number]): void {
        const choice = template?.name ?? 'scratch'
        if (choice !== selectedTemplate) {
            setName(template?.name ?? '')
            setFocus(template?.focus ?? '')
        }
        setSelectedTemplate(choice)
        setChoosingTemplate(false)
        posthog.capture('pattern configuration template selected', { template: choice })
    }

    if (choosingTemplate) {
        const cardClass =
            'w-full cursor-pointer rounded-lg border text-left transition-colors hover:border-accent hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-accent motion-reduce:transition-none'
        return (
            <div className="space-y-4">
                <button
                    type="button"
                    className={cn(
                        cardClass,
                        'flex items-center gap-2 border-dashed px-3 py-2.5 font-semibold',
                        selectedTemplate === 'scratch' && 'border-accent'
                    )}
                    onClick={() => chooseTemplate()}
                >
                    <IconPlus className="size-4 text-secondary" aria-hidden />
                    Start from scratch
                    <IconChevronRight className="ml-auto size-4 text-muted" aria-hidden />
                </button>
                <section aria-labelledby="pattern-suggested-questions">
                    <h3 id="pattern-suggested-questions" className="m-0 mb-2 text-sm font-semibold">
                        Suggested questions
                    </h3>
                    <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,210px),1fr))] gap-2">
                        {templates.map((template) => (
                            <button
                                type="button"
                                key={template.name}
                                className={cn(
                                    cardClass,
                                    'flex items-start gap-2.5 bg-surface-primary p-3',
                                    selectedTemplate === template.name && 'border-accent'
                                )}
                                onClick={() => chooseTemplate(template)}
                            >
                                <template.icon className="mt-0.5 size-4 shrink-0 text-secondary" aria-hidden />
                                <span className="flex min-w-0 flex-col gap-1">
                                    <strong className="text-sm font-semibold">{template.name}</strong>
                                    <span className="text-xs text-secondary">{template.description}</span>
                                </span>
                            </button>
                        ))}
                    </div>
                </section>

                <LemonButton type="secondary" onClick={onCancel}>
                    Back
                </LemonButton>
            </div>
        )
    }

    const items = analysisLevel === 'trace' ? 'traces' : 'generations'
    return (
        <div className="space-y-4">
            <div>
                <label htmlFor="pattern-configuration-name" className="font-semibold text-sm mb-1 block">
                    Name
                </label>
                <LemonInput
                    id="pattern-configuration-name"
                    maxLength={100}
                    value={name}
                    onChange={setName}
                    placeholder="e.g. Support requests"
                    fullWidth
                />
            </div>
            <div>
                <label className="font-semibold text-sm mb-1 block">Scope</label>
                <LemonSegmentedButton
                    value={analysisLevel}
                    onChange={setAnalysisLevel}
                    options={[
                        { value: 'trace', label: 'Traces' },
                        { value: 'generation', label: 'Generations' },
                    ]}
                    size="small"
                />
            </div>
            <div>
                <label htmlFor="pattern-configuration-focus" className="font-semibold text-sm mb-1 block">
                    What should each {analysisLevel} summary focus on?
                </label>
                <LemonTextArea
                    id="pattern-configuration-focus"
                    aria-describedby="pattern-configuration-focus-hint"
                    placeholder="For example, describe the task the user wanted to complete."
                    value={focus}
                    onChange={setFocus}
                    maxLength={2000}
                    rows={4}
                />
                <p id="pattern-configuration-focus-hint" className="text-xs text-muted mt-1">
                    We group {items} with similar summaries into patterns. Leave blank to use the default summary.
                </p>
                {job.id && focus.trim() !== (job.focus ?? '') && (
                    <p className="text-xs text-muted mt-1">
                        This change applies to newly sampled {items}. Earlier runs keep their original focus.
                    </p>
                )}
            </div>
            <div>
                <label className="font-semibold text-sm mb-1 block">Filters</label>
                <div className="text-xs text-muted mb-2">Include sampled {items} that match these filters.</div>
                <PropertyFilters
                    propertyFilters={eventFilters}
                    onChange={(properties) => setEventFilters(properties)}
                    pageKey={`llma-clustering-job-editor-${job.id ?? 'new'}`}
                    taxonomicGroupTypes={[
                        TaxonomicFilterGroupType.EventProperties,
                        TaxonomicFilterGroupType.EventMetadata,
                        TaxonomicFilterGroupType.PersonProperties,
                        TaxonomicFilterGroupType.Cohorts,
                    ]}
                    addText="Add filter"
                    hasRowOperator={false}
                    sendAllKeyUpdates
                    allowRelativeDateOptions={false}
                />
            </div>
            <p className="text-xs text-muted">Runs daily when at least 10 sampled {items} qualify.</p>
            {job.id && <LemonSwitch checked={enabled} onChange={setEnabled} label="Configuration enabled" />}
            <div className="flex justify-end gap-2">
                {job.id && (
                    <div className="mr-auto">
                        <DeletePatternConfigurationButton id={job.id} name={job.name ?? name} />
                    </div>
                )}
                <LemonButton
                    type="secondary"
                    data-attr="llma-clustering-job-cancel"
                    onClick={() => (job.id ? onCancel() : setChoosingTemplate(true))}
                >
                    {job.id ? 'Cancel' : 'Back'}
                </LemonButton>
                <AccessControlAction
                    resourceType={AccessControlResourceType.AiObservabilityClusters}
                    minAccessLevel={AccessControlLevel.Editor}
                >
                    {({ disabledReason: accessDisabledReason }) => (
                        <LemonButton
                            type="primary"
                            data-attr="llma-clustering-job-save"
                            disabledReason={!name.trim() ? 'Name is required' : accessDisabledReason}
                            loading={saving}
                            onClick={() =>
                                onSave({
                                    name: name.trim(),
                                    focus: focus.trim(),
                                    analysis_level: analysisLevel,
                                    event_filters: eventFilters as Record<string, unknown>[],
                                    enabled,
                                })
                            }
                        >
                            {job.id ? 'Save changes' : 'Create configuration'}
                        </LemonButton>
                    )}
                </AccessControlAction>
            </div>
        </div>
    )
}
