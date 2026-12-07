import posthog from 'posthog-js'
import { useState } from 'react'

import { LemonButton, LemonInput, LemonSegmentedButton, LemonSwitch, LemonTextArea } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { AccessControlLevel, AccessControlResourceType, type AnyPropertyFilter } from '~/types'

import type { ClusteringJobApi } from '../generated/api.schemas'
import type { ClusteringJobInput } from './clusteringJobsLogic'
import { DeletePatternConfigurationButton } from './DeletePatternConfigurationButton'

const templates = [
    {
        name: 'Intent',
        description: 'What users want the AI to do',
        focus: 'Describe the task the user wanted to accomplish. Use similar wording for similar requests, even when users phrase them differently.',
    },
    {
        name: 'Outcome',
        description: 'Whether users got what they needed',
        focus: 'Describe what the user asked for and what they received. If the available evidence leaves the outcome unclear, say so.',
    },
    {
        name: 'Issues',
        description: 'What went wrong and how it affected the task',
        focus: 'Identify the step that went wrong, what happened, and whether the AI recovered. Only name a cause when the evidence supports it.',
    },
    {
        name: 'Capability gaps',
        description: 'What users ask for that the AI cannot do yet',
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
        return (
            <div className="space-y-4">
                <h3 className="text-base">Choose a starting point</h3>
                <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,210px),1fr))] gap-2">
                    <LemonButton
                        type="secondary"
                        fullWidth
                        active={selectedTemplate === 'scratch'}
                        onClick={() => chooseTemplate()}
                    >
                        <span className="block py-2">
                            <strong className="block">Start from scratch</strong>
                            <span className="block font-normal text-secondary">Choose your own focus</span>
                        </span>
                    </LemonButton>
                    {templates.map((template) => (
                        <LemonButton
                            key={template.name}
                            active={selectedTemplate === template.name}
                            type="secondary"
                            fullWidth
                            onClick={() => chooseTemplate(template)}
                        >
                            <span className="block py-2">
                                <strong className="block">{template.name}</strong>
                                <span className="block font-normal text-secondary">{template.description}</span>
                            </span>
                        </LemonButton>
                    ))}
                </div>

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
                    What should Patterns look for in each {analysisLevel}?
                </label>
                <LemonTextArea
                    id="pattern-configuration-focus"
                    value={focus}
                    onChange={setFocus}
                    maxLength={2000}
                    rows={4}
                />
                <p className="text-xs text-muted mt-1">
                    Leave blank to group similar {items} using their standard summaries.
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
            <p className="text-sm text-secondary">Patterns runs daily on sampled data.</p>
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
