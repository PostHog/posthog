import {
    MAX_NOTEBOOK_VARIABLE_LIST_ITEMS,
    MAX_NOTEBOOK_VARIABLE_VALUE_CHARS,
    type NotebookVariable,
    type NotebookVariableValue,
} from 'scenes/notebooks/Notebook/notebookVariables'

import { isAbsoluteAppDate } from './AppBuilder/notebookAppDate'
import type { NotebookAppBlockApi } from './generated/api.schemas'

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

type AppInputConstraints = Pick<NotebookAppBlockApi, 'input_kind' | 'min' | 'max' | 'step' | 'options'>

function validSliderValue(block: AppInputConstraints, value: NotebookVariableValue): boolean {
    const min = block.min ?? 0
    const max = block.max ?? 100
    const step = block.step ?? 1
    if (typeof value !== 'number' || value < min || value > max || step <= 0) {
        return false
    }
    const tick = (value - min) / step
    return Math.abs(tick - Math.round(tick)) < 1e-8
}

export function allowedByInput(block: AppInputConstraints, value: NotebookVariableValue): boolean {
    if (block.input_kind === 'select') {
        const options = block.options ?? []
        return (Array.isArray(value) ? value : [value]).every((item) => options.includes(String(item)))
    }
    return block.input_kind !== 'slider' || validSliderValue(block, value)
}
