import { useState } from 'react'

import { LemonButton, LemonCheckbox, LemonInput, LemonLabel, LemonModal, LemonSelect } from '@posthog/lemon-ui'

import type { NotebookChartAppearanceApi } from '../generated/api.schemas'

export function NotebookChartAppearanceEditor({
    setting,
    overrides,
    onSave,
    onClose,
}: {
    setting: NotebookChartAppearanceApi
    overrides?: NotebookChartAppearanceApi
    onSave: (setting: NotebookChartAppearanceApi) => void
    onClose: () => void
}): JSX.Element {
    const [draft, setDraft] = useState(setting)
    return (
        <LemonModal title="Edit appearance" onClose={onClose} width={480}>
            <div className="flex flex-col gap-4 ph-no-capture">
                <div className="flex flex-col gap-1">
                    <LemonLabel>Title</LemonLabel>
                    <LemonInput
                        aria-label="Title"
                        value={draft.title ?? ''}
                        maxLength={256}
                        onChange={(title) => setDraft({ ...draft, title })}
                    />
                </div>
                <div className="flex flex-col gap-1">
                    <LemonLabel>Color</LemonLabel>
                    <LemonSelect
                        aria-label="Color"
                        fullWidth
                        value={draft.color ?? 'blue'}
                        onChange={(color) => setDraft({ ...draft, color })}
                        options={[
                            { value: 'blue', label: 'Blue' },
                            { value: 'purple', label: 'Purple' },
                            { value: 'green', label: 'Green' },
                            { value: 'orange', label: 'Orange' },
                            { value: 'red', label: 'Red' },
                        ]}
                    />
                </div>
                <div className="flex flex-col gap-1">
                    <LemonLabel>Number format</LemonLabel>
                    <LemonSelect
                        aria-label="Number format"
                        fullWidth
                        value={draft.number_format ?? 'number'}
                        onChange={(number_format) => setDraft({ ...draft, number_format })}
                        options={[
                            { value: 'number', label: 'Number' },
                            { value: 'integer', label: 'Whole number' },
                            { value: 'compact', label: 'Compact' },
                            { value: 'percent', label: 'Percent (0–1)' },
                        ]}
                    />
                </div>
                <LemonCheckbox
                    label="Show legend"
                    checked={draft.show_legend ?? true}
                    onChange={(show_legend) => setDraft({ ...draft, show_legend })}
                />
                <div className="flex justify-end gap-2">
                    <LemonButton onClick={() => onSave({ id: setting.id })}>Reset to generated values</LemonButton>
                    <LemonButton onClick={onClose}>Cancel</LemonButton>
                    <LemonButton
                        type="primary"
                        disabledReason={
                            draft.title?.includes('\0') ? 'Remove the invalid character from the title.' : undefined
                        }
                        onClick={() =>
                            onSave({
                                ...overrides,
                                ...Object.fromEntries(
                                    Object.entries(draft).filter(
                                        ([key, value]) => value !== setting[key as keyof NotebookChartAppearanceApi]
                                    )
                                ),
                                id: setting.id,
                            })
                        }
                    >
                        Apply
                    </LemonButton>
                </div>
            </div>
        </LemonModal>
    )
}
