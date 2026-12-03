import { useState } from 'react'

import { LemonBanner, LemonButton, LemonModal } from '@posthog/lemon-ui'

import { TaxonomicFilter } from 'lib/components/TaxonomicFilter/TaxonomicFilter'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { Popover } from 'lib/lemon-ui/Popover/Popover'
import { MarkdownNotebookExperimentPicker } from 'scenes/notebooks/Notebook/MarkdownNotebookExperimentPicker'

import { type AnalysisTemplateKind, type AnalysisTemplateOptions } from './analysisTemplates'

const EVENT_LABELS = {
    activation: ['Signup event', 'Activation event'],
    retention: ['Starting event', 'Returning event'],
    funnel: ['Entry event', 'Conversion event'],
}

export function NotebookAnalysisTemplateForm({
    onSubmit,
    kind,
    saving,
    onClose,
}: {
    onSubmit: (sources: AnalysisTemplateOptions) => Promise<string | null>
    kind: AnalysisTemplateKind
    saving: boolean
    onClose: () => void
}): JSX.Element {
    const [entry, setEntry] = useState('')
    const [outcome, setOutcome] = useState('')
    const [experiment, setExperiment] = useState<{ id: number; label: string } | null>(null)
    const [picker, setPicker] = useState<string | null>(null)
    const [error, setError] = useState<string | null>(null)
    const fields =
        kind === 'experiment'
            ? [{ key: 'experiment', label: 'Experiment', value: experiment?.label ?? '' }]
            : [
                  {
                      key: 'entry',
                      label: EVENT_LABELS[kind][0],
                      value: entry,
                  },
                  {
                      key: 'outcome',
                      label: EVENT_LABELS[kind][1],
                      value: outcome,
                  },
              ]
    return (
        <>
            <LemonModal.Content>
                <fieldset disabled={saving} className="m-0 p-0 border-0 flex flex-col gap-4">
                    <p className="m-0">
                        Choose sources for your analysis. Existing notebook content and app cards are kept.
                    </p>
                    {error && <LemonBanner type="error">{error}</LemonBanner>}
                    {fields.map((field) => {
                        if (field.key === 'experiment') {
                            return (
                                <div key={field.key} className="flex flex-col gap-1">
                                    <span className="font-medium">Experiment</span>
                                    <LemonButton type="secondary" onClick={() => setPicker('experiment')}>
                                        {field.value || 'Choose an experiment'}
                                    </LemonButton>
                                    <MarkdownNotebookExperimentPicker
                                        isOpen={picker === 'experiment'}
                                        title="Choose an experiment"
                                        onClose={() => setPicker(null)}
                                        onSelect={(id) => {
                                            setExperiment({ id, label: `Experiment ${id}` })
                                            setPicker(null)
                                        }}
                                    />
                                </div>
                            )
                        }
                        const group = TaxonomicFilterGroupType.Events
                        return (
                            <div key={field.key} className="flex flex-col gap-1">
                                <span className="font-medium">{field.label}</span>
                                <Popover
                                    visible={picker === field.key}
                                    placement="bottom-start"
                                    onClickOutside={() => setPicker(null)}
                                    overlay={
                                        <TaxonomicFilter
                                            taxonomicGroupTypes={[group]}
                                            groupType={group}
                                            onChange={(_, value) => {
                                                if (typeof value === 'string') {
                                                    if (field.key === 'entry') {
                                                        setEntry(value)
                                                    } else {
                                                        setOutcome(value)
                                                    }
                                                }
                                                setPicker(null)
                                            }}
                                        />
                                    }
                                >
                                    <LemonButton
                                        type="secondary"
                                        aria-label={field.label}
                                        onClick={() => setPicker(field.key)}
                                    >
                                        {field.value || 'Choose an event'}
                                    </LemonButton>
                                </Popover>
                            </div>
                        )
                    })}
                    {kind === 'retention' && (
                        <p className="text-secondary m-0">
                            Starts with first-time retention over eight daily intervals. Edit the source insight to
                            change the window.
                        </p>
                    )}
                </fieldset>
            </LemonModal.Content>
            <LemonModal.Footer>
                <LemonButton onClick={onClose} disabled={saving}>
                    Cancel
                </LemonButton>
                <LemonButton
                    type="primary"
                    loading={saving}
                    disabledReason={
                        kind === 'experiment'
                            ? !experiment
                                ? 'Choose an experiment.'
                                : undefined
                            : !entry || !outcome
                              ? 'Choose both events.'
                              : undefined
                    }
                    onClick={async () => {
                        if (saving || (kind === 'experiment' && !experiment)) {
                            return
                        }
                        setError(null)
                        try {
                            const saveError = await onSubmit(
                                kind === 'experiment'
                                    ? { kind, experimentId: experiment!.id }
                                    : { kind, entryEvent: entry, outcomeEvent: outcome }
                            )
                            if (saveError) {
                                setError(saveError)
                                return
                            }
                            onClose()
                        } catch (error) {
                            setError(
                                error instanceof Error ? error.message : 'Could not save this template. Try again.'
                            )
                        }
                    }}
                >
                    Save to draft
                </LemonButton>
            </LemonModal.Footer>
        </>
    )
}
