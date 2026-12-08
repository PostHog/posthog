import { combineUrl } from 'kea-router'

import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'
import { urls } from 'scenes/urls'

import type { NotebookAppBlockApi } from '../generated/api.schemas'
import { acceptsNotebookInputValue, allowedByInput } from '../notebookInputValue'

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
