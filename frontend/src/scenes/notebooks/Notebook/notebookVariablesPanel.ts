import {
    MAX_NOTEBOOK_VARIABLES,
    MAX_NOTEBOOK_VARIABLE_LIST_ITEMS,
    MAX_NOTEBOOK_VARIABLE_VALUE_CHARS,
    NOTEBOOK_VARIABLE_TYPES,
    NotebookVariable,
    NotebookVariableType,
    NotebookVariableValue,
    coerceNotebookVariableValue,
} from './notebookVariables'

const TYPE_LABELS: Record<NotebookVariableType, string> = {
    string: 'String',
    number: 'Number',
    boolean: 'Boolean',
    date: 'Date',
    list: 'List of text',
}

export const NOTEBOOK_VARIABLE_TYPE_OPTIONS = NOTEBOOK_VARIABLE_TYPES.map((type) => ({
    value: type,
    label: TYPE_LABELS[type],
}))

const DEFAULT_VALUE_BY_TYPE: Record<NotebookVariableType, NotebookVariableValue> = {
    string: '',
    number: 0,
    boolean: false,
    date: '',
    list: [],
}

export const READ_ONLY_REASON = 'This notebook is read-only'

export const variableDisplayName = (variable: NotebookVariable, index: number): string =>
    variable.name || `variable ${index + 1}`

export function updateNotebookVariable(
    variables: NotebookVariable[],
    index: number,
    patch: Partial<NotebookVariable>
): NotebookVariable[] {
    return variables.map((variable, i) => (i === index ? { ...variable, ...patch } : variable))
}

export function changeNotebookVariableType(
    variables: NotebookVariable[],
    index: number,
    type: NotebookVariableType
): NotebookVariable[] {
    const variable = variables[index]
    return updateNotebookVariable(variables, index, {
        type,
        // A value left over from the previous type would serialize as the wrong shape, so refit it.
        value: coerceNotebookVariableValue(type, variable.value) ?? DEFAULT_VALUE_BY_TYPE[type],
    })
}

export const removeNotebookVariable = (variables: NotebookVariable[], index: number): NotebookVariable[] =>
    variables.filter((_, i) => i !== index)

export const addNotebookVariable = (variables: NotebookVariable[]): NotebookVariable[] => [
    ...variables,
    { name: '', type: 'string', value: '' },
]

export function addNotebookVariableDisabledReason(
    variables: NotebookVariable[],
    disabled: boolean
): string | undefined {
    if (disabled) {
        return READ_ONLY_REASON
    }
    return variables.length >= MAX_NOTEBOOK_VARIABLES
        ? `A notebook can have up to ${MAX_NOTEBOOK_VARIABLES} variables`
        : undefined
}

export function getNotebookVariableListError(items: string[]): string | null {
    const totalChars = items.reduce((total, item) => total + Array.from(item).length, 0)
    return items.length > MAX_NOTEBOOK_VARIABLE_LIST_ITEMS || totalChars > MAX_NOTEBOOK_VARIABLE_VALUE_CHARS
        ? `Use up to ${MAX_NOTEBOOK_VARIABLE_LIST_ITEMS} items and ${MAX_NOTEBOOK_VARIABLE_VALUE_CHARS} characters in total.`
        : null
}
