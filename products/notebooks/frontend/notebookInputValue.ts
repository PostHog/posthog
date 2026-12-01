import {
    MAX_NOTEBOOK_VARIABLE_LIST_ITEMS,
    MAX_NOTEBOOK_VARIABLE_VALUE_CHARS,
    type NotebookVariable,
    type NotebookVariableValue,
} from 'scenes/notebooks/Notebook/notebookVariables'

import { isAbsoluteAppDate } from './AppBuilder/notebookAppDate'

function isText(value: unknown): value is string {
    return (
        typeof value === 'string' &&
        value.length <= 2 * MAX_NOTEBOOK_VARIABLE_VALUE_CHARS &&
        Array.from(value).length <= MAX_NOTEBOOK_VARIABLE_VALUE_CHARS
    )
}

function validList(value: unknown): boolean {
    if (!Array.isArray(value) || value.length > MAX_NOTEBOOK_VARIABLE_LIST_ITEMS || !value.every(isText)) {
        return false
    }
    return value.reduce((size, item) => size + Array.from(item).length, 0) <= MAX_NOTEBOOK_VARIABLE_VALUE_CHARS
}

const acceptsValue: Record<NotebookVariable['type'], (value: unknown) => boolean> = {
    string: isText,
    list: validList,
    boolean: (value) => typeof value === 'boolean',
    number: (value) => typeof value === 'number' && Number.isFinite(value),
    date: (value) => isText(value) && isAbsoluteAppDate(value),
}

export function acceptsNotebookInputValue(
    type: NotebookVariable['type'],
    value: unknown
): value is NotebookVariableValue {
    return value === null ? type !== 'list' : acceptsValue[type](value)
}
