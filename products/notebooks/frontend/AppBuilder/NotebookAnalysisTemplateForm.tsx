import { useState } from 'react'

import { LemonBanner, LemonButton, LemonModal } from '@posthog/lemon-ui'

import { TaxonomicFilter } from 'lib/components/TaxonomicFilter/TaxonomicFilter'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { Popover } from 'lib/lemon-ui/Popover/Popover'

import { type AnalysisTemplateKind } from './analysisTemplates'
import { notebookAppLogic } from './notebookAppLogic'

export function NotebookAnalysisTemplateForm({
    shortId,
    kind,
    saving,
    onClose,
}: {
    shortId: string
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
                      label:
                          kind === 'activation'
                              ? 'Signup event'
                              : kind === 'retention'
                                ? 'Starting event'
                                : 'Entry event',
                      value: entry,
                  },
                  {
                      key: 'outcome',
                      label:
                          kind === 'activation'
                              ? 'Activation event'
                              : kind === 'retention'
                                ? 'Returning event'
                                : 'Conversion event',
                      value: outcome,
                  },
              ]
    return (
        <>
            <LemonModal.Content>
                <fieldset disabled={saving} className="m-0 p-0 border-0 flex flex-col gap-4">
                    <p className="m-0">
                        Add source cells and a review tab to this draft. Existing notebook content and app cards are
                        kept.
                    </p>
                    {error && <LemonBanner type="error">{error}</LemonBanner>}
                    {fields.map((field) => {
                        const group =
                            field.key === 'experiment'
                                ? TaxonomicFilterGroupType.Experiments
                                : TaxonomicFilterGroupType.Events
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
                                            onChange={(_, value, item) => {
                                                if (
                                                    field.key === 'experiment' &&
                                                    Number.isSafeInteger(Number(value)) &&
                                                    Number(value) > 0
                                                ) {
                                                    setExperiment({
                                                        id: Number(value),
                                                        label: String(item?.name || value),
                                                    })
                                                } else if (typeof value === 'string') {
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
                                        {field.value ||
                                            (field.key === 'experiment' ? 'Choose an experiment' : 'Choose an event')}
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
                            const logic = notebookAppLogic({ shortId })
                            await logic.asyncActions.createAnalysisTemplate(
                                kind === 'experiment'
                                    ? { kind, experimentId: experiment!.id }
                                    : { kind, entryEvent: entry, outcomeEvent: outcome }
                            )
                            if (logic.values.error) {
                                setError(logic.values.error)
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
                    Add to draft
                </LemonButton>
            </LemonModal.Footer>
        </>
    )
}
