import { useState } from 'react'

import { LemonInputSelect } from 'lib/lemon-ui/LemonInputSelect'
import {
    MAX_NOTEBOOK_VARIABLE_LIST_ITEMS,
    type NotebookVariableValue,
} from 'scenes/notebooks/Notebook/notebookVariables'
import { getNotebookVariableListError } from 'scenes/notebooks/Notebook/notebookVariablesPanel'

export function NotebookVariableListInput({
    id,
    value,
    options,
    maskValues,
    disabled,
    size,
    onChange,
}: {
    id: string
    value: NotebookVariableValue
    options?: string[]
    maskValues?: boolean
    disabled: boolean
    size?: 'small'
    onChange: (value: string[]) => void
}): JSX.Element {
    const [error, setError] = useState('')
    return (
        <div>
            <LemonInputSelect
                id={id}
                className={maskValues ? 'ph-no-capture' : undefined}
                popoverClassName={maskValues ? 'ph-no-capture' : undefined}
                mode="multiple"
                fullWidth
                size={size}
                disabled={disabled}
                value={Array.isArray(value) ? value : []}
                options={options && [...new Set(options.filter(Boolean))].map((key) => ({ key, label: key }))}
                allowCustomValues={options === undefined}
                disableCommaSplitting
                placeholder={options ? 'Select values' : 'Add a value'}
                limit={MAX_NOTEBOOK_VARIABLE_LIST_ITEMS}
                bulkActions={options ? 'clear-all' : undefined}
                onChange={(items) => {
                    const listError = getNotebookVariableListError(items)
                    if (listError) {
                        setError(listError)
                        return
                    }
                    setError('')
                    onChange(items)
                }}
            />
            {error && (
                <span role="alert" className="text-danger text-xs">
                    {error}
                </span>
            )}
        </div>
    )
}
