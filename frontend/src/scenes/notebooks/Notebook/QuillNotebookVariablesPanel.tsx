import { useId, useState } from 'react'

import { IconPlus, IconTrash } from '@posthog/icons'
import {
    Button,
    Card,
    CardContent,
    Checkbox,
    Field,
    FieldError,
    Input,
    Label,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Text,
} from '@posthog/quill'

import { QuillSortableChipInput } from 'lib/components/QuillSortableChipInput/QuillSortableChipInput'

import {
    MAX_NOTEBOOK_VARIABLE_LIST_ITEMS,
    MAX_NOTEBOOK_VARIABLE_VALUE_CHARS,
    NotebookVariable,
    NotebookVariableType,
    NotebookVariableValue,
} from './notebookVariables'
import type { NotebookVariablesPanelProps } from './NotebookVariablesBar'
import {
    NOTEBOOK_VARIABLE_TYPE_OPTIONS,
    READ_ONLY_REASON,
    addNotebookVariable,
    addNotebookVariableDisabledReason,
    changeNotebookVariableType,
    getNotebookVariableListError,
    removeNotebookVariable,
    updateNotebookVariable,
    variableDisplayName,
} from './notebookVariablesPanel'

type ValueInputProps = {
    variable: NotebookVariable
    controlId: string
    disabledReason: string | undefined
    onChange: (value: NotebookVariableValue) => void
}

function QuillNotebookVariableListInput({
    variable,
    controlId,
    disabledReason,
    onChange,
}: ValueInputProps): JSX.Element {
    const [error, setError] = useState<string | null>(null)
    return (
        <>
            <QuillSortableChipInput
                id={controlId}
                value={Array.isArray(variable.value) ? variable.value : []}
                limit={MAX_NOTEBOOK_VARIABLE_LIST_ITEMS}
                placeholder="Add a value"
                disabledReason={disabledReason}
                onChange={(items) => {
                    const nextError = getNotebookVariableListError(items)
                    setError(nextError)
                    if (!nextError) {
                        onChange(items)
                    }
                }}
            />
            {error ? <FieldError>{error}</FieldError> : null}
        </>
    )
}

function QuillNotebookVariableValueInput(props: ValueInputProps): JSX.Element {
    const { variable, controlId, disabledReason, onChange } = props
    switch (variable.type) {
        case 'list':
            return <QuillNotebookVariableListInput {...props} />
        case 'boolean':
            return (
                <Checkbox
                    id={controlId}
                    checked={variable.value === true}
                    disabledReason={disabledReason}
                    onCheckedChange={(checked) => onChange(checked)}
                />
            )
        case 'number':
            return (
                <Input
                    id={controlId}
                    type="number"
                    disabledReason={disabledReason}
                    value={typeof variable.value === 'number' ? variable.value : ''}
                    onChange={(event) => onChange(event.target.value === '' ? null : Number(event.target.value))}
                />
            )
        case 'date':
            return (
                <Input
                    id={controlId}
                    type="date"
                    disabledReason={disabledReason}
                    value={typeof variable.value === 'string' ? variable.value : ''}
                    onChange={(event) => onChange(event.target.value)}
                />
            )
        default:
            return (
                <Input
                    id={controlId}
                    disabledReason={disabledReason}
                    maxLength={MAX_NOTEBOOK_VARIABLE_VALUE_CHARS}
                    value={typeof variable.value === 'string' ? variable.value : ''}
                    onChange={(event) => onChange(event.target.value)}
                />
            )
    }
}

function QuillNotebookVariableRow({
    variables,
    index,
    error,
    controlId,
    disabledReason,
    onChange,
}: {
    variables: NotebookVariable[]
    index: number
    error: string | null
    controlId: string
    disabledReason: string | undefined
    onChange: (next: NotebookVariable[]) => void
}): JSX.Element {
    const variable = variables[index]
    const displayName = variableDisplayName(variable, index)

    return (
        <Field>
            <div className="flex flex-wrap items-start gap-2">
                <Input
                    className="w-40 font-mono"
                    placeholder="variable_name"
                    value={variable.name}
                    disabledReason={disabledReason}
                    onChange={(event) =>
                        onChange(updateNotebookVariable(variables, index, { name: event.target.value }))
                    }
                    aria-label={`Name of variable ${index + 1}`}
                />
                <Select<NotebookVariableType>
                    items={NOTEBOOK_VARIABLE_TYPE_OPTIONS}
                    value={variable.type}
                    onValueChange={(type) => type && onChange(changeNotebookVariableType(variables, index, type))}
                >
                    <SelectTrigger
                        className="w-28"
                        aria-label={`Type of ${displayName}`}
                        disabledReason={disabledReason}
                    >
                        <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                        {NOTEBOOK_VARIABLE_TYPE_OPTIONS.map((option) => (
                            <SelectItem key={option.value} value={option.value}>
                                {option.label}
                            </SelectItem>
                        ))}
                    </SelectContent>
                </Select>
                <div className="flex min-w-40 flex-1 flex-col gap-1">
                    {/* The name sits in an editable field, so it cannot label the value. A hidden label gives the control its own name. */}
                    <Label htmlFor={controlId} className="sr-only">
                        {`Value of ${displayName}`}
                    </Label>
                    <QuillNotebookVariableValueInput
                        variable={variable}
                        controlId={controlId}
                        disabledReason={disabledReason}
                        onChange={(value) => onChange(updateNotebookVariable(variables, index, { value }))}
                    />
                </div>
                <Button
                    size="icon"
                    tooltip="Remove variable"
                    aria-label={`Remove ${displayName}`}
                    disabledReason={disabledReason}
                    onClick={() => onChange(removeNotebookVariable(variables, index))}
                >
                    <IconTrash />
                </Button>
            </div>
            {error ? <FieldError>{error}</FieldError> : null}
        </Field>
    )
}

export function QuillNotebookVariablesPanel({
    variables,
    errors,
    disabled,
    onChange,
}: NotebookVariablesPanelProps): JSX.Element {
    // Scoped to this panel: two panels on one page would otherwise point their labels at each other's inputs.
    const idPrefix = useId()
    const disabledReason = disabled ? READ_ONLY_REASON : undefined

    return (
        <Card size="sm" className="NotebookVariables w-full min-w-0">
            <CardContent className="flex flex-col gap-2">
                {variables.length === 0 ? (
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        No variables yet. Add one, then read it as <code>{'{name}'}</code> in a SQL cell or as a plain
                        variable in a Python cell.
                    </Text>
                ) : (
                    variables.map((_, index) => (
                        <QuillNotebookVariableRow
                            key={index}
                            variables={variables}
                            index={index}
                            error={errors[index]}
                            controlId={`${idPrefix}-${index}`}
                            disabledReason={disabledReason}
                            onChange={onChange}
                        />
                    ))
                )}
                <div>
                    <Button
                        variant="outline"
                        disabledReason={addNotebookVariableDisabledReason(variables, disabled)}
                        onClick={() => onChange(addNotebookVariable(variables))}
                    >
                        <IconPlus />
                        Add variable
                    </Button>
                </div>
            </CardContent>
        </Card>
    )
}
