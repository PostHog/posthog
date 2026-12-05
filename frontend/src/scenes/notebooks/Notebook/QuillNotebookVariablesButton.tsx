import { useActions, useValues } from 'kea'

import { IconBrackets } from '@posthog/icons'
import { Toggle } from '@posthog/quill'

import { isMarkdownNotebookContent } from './markdownNotebookV2'
import { notebookLogic } from './notebookLogic'
import { notebookSettingsLogic } from './notebookSettingsLogic'

export function QuillNotebookVariablesButton(): JSX.Element | null {
    const { content, variables, showVariables } = useValues(notebookLogic)
    const { setShowVariables } = useActions(notebookSettingsLogic)

    // Only the revamped cells read variables, so the toggle stays out of other notebooks.
    if (!isMarkdownNotebookContent(content)) {
        return null
    }

    return (
        <Toggle
            pressed={showVariables}
            onPressedChange={(pressed) => setShowVariables(pressed)}
            data-attr="notebook-variables-toggle"
        >
            <IconBrackets />
            {variables.length ? `Variables (${variables.length})` : 'Variables'}
        </Toggle>
    )
}
