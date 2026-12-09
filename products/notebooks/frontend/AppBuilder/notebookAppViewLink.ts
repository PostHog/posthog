import { combineUrl } from 'kea-router'

import { type NotebookVariable, type NotebookVariableValue } from 'scenes/notebooks/Notebook/notebookVariables'
import { urls } from 'scenes/urls'

import type { NotebookAppBlockApi } from '../generated/api.schemas'
import { acceptsNotebookInputValue } from '../notebookInputValue'

function validSliderValue(block: NotebookAppBlockApi, value: NotebookVariableValue): boolean {
    const min = block.min ?? 0
    const max = block.max ?? 100
    const step = block.step ?? 1
    if (typeof value !== 'number' || value < min || value > max || step <= 0) {
        return false
    }
    const tick = (value - min) / step
    return Math.abs(tick - Math.round(tick)) < 1e-8
}

function allowedByInput(block: NotebookAppBlockApi, value: NotebookVariableValue): boolean {
    if (block.input_kind === 'select') {
        const options = block.options ?? []
        return (Array.isArray(value) ? value : [value]).every((item) => options.includes(String(item)))
    }
    return block.input_kind !== 'slider' || validSliderValue(block, value)
}

export function restoreAppInputs(
    defaults: NotebookVariable[],
    linked: unknown,
    blocks: NotebookAppBlockApi[]
): NotebookVariable[] {
    if (!linked || typeof linked !== 'object' || Array.isArray(linked)) {
        return defaults
    }
    return defaults.map((variable) => {
        const value: unknown = Object.getOwnPropertyDescriptor(linked, variable.name)?.value
        const inputs = blocks.filter((block) => block.kind === 'input' && block.variable === variable.name)
        return acceptsNotebookInputValue(variable.type, value) &&
            (inputs.length === 0 || inputs.some((block) => allowedByInput(block, value)))
            ? { ...variable, value }
            : variable
    })
}

export function notebookAppViewPath(
    project: string,
    shortId: string,
    tab: string,
    variables: NotebookVariable[]
): string {
    const inputs = Object.fromEntries(variables.map(({ name, value }) => [name, value]))
    return combineUrl(urls.project(project, urls.notebook(shortId)), { view: 'app' }, { appView: { tab, inputs } }).url
}

export function notebookAppViewLink(
    project: string,
    shortId: string,
    tab: string,
    variables: NotebookVariable[]
): string {
    return urls.absolute(notebookAppViewPath(project, shortId, tab, variables))
}
