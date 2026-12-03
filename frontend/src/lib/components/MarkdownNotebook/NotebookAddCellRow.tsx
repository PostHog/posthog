import { IconCode, IconPencil, IconPlus } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { getMarkdownNotebookComponentDefinition } from './registry'
import { NotebookComponentRegistry } from './types'

export function NotebookAddCellRow({
    registry,
    cellTagNames,
    onOpenInsertMenu,
    onAddText,
    onAddCell,
}: {
    registry: NotebookComponentRegistry
    cellTagNames: string[]
    onOpenInsertMenu: () => void
    onAddText: () => void
    onAddCell: (tagName: string) => void
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const cellDefinitions = cellTagNames.flatMap((tagName) => {
        const definition = getMarkdownNotebookComponentDefinition(registry, tagName)
        return definition?.insertCommand ? [{ tagName, definition }] : []
    })

    if (quillSurface) {
        return (
            <div
                data-quill
                className="MarkdownNotebook__jupyter-add-cell"
                contentEditable={false}
                data-attr="notebook-jupyter-add-cell"
            >
                <Button
                    variant="outline"
                    size="icon"
                    aria-label="Add a cell"
                    tooltip="Add a cell"
                    data-attr="notebook-jupyter-add-cell-menu"
                    onClick={onOpenInsertMenu}
                >
                    <IconPlus />
                </Button>
                <Button variant="outline" data-attr="notebook-jupyter-add-text" onClick={onAddText}>
                    <IconPencil />
                    Add text
                </Button>
                {cellDefinitions.map(({ tagName, definition }) => (
                    <Button
                        key={tagName}
                        variant="outline"
                        data-attr="notebook-jupyter-add-code"
                        onClick={() => onAddCell(tagName)}
                    >
                        {definition.icon ?? <IconCode />}
                        {`Add ${definition.label}`}
                    </Button>
                ))}
            </div>
        )
    }

    return (
        <div
            className="MarkdownNotebook__jupyter-add-cell"
            contentEditable={false}
            data-attr="notebook-jupyter-add-cell"
        >
            <LemonButton
                size="small"
                type="secondary"
                aria-label="Add a cell"
                tooltip="Add a cell"
                data-attr="notebook-jupyter-add-cell-menu"
                onClick={onOpenInsertMenu}
            >
                /
            </LemonButton>
            <LemonButton size="small" type="secondary" data-attr="notebook-jupyter-add-text" onClick={onAddText}>
                Add text
            </LemonButton>
            {cellDefinitions.map(({ tagName, definition }) => (
                <LemonButton
                    key={tagName}
                    size="small"
                    type="secondary"
                    data-attr="notebook-jupyter-add-code"
                    onClick={() => onAddCell(tagName)}
                >
                    {`Add ${definition.label}`}
                </LemonButton>
            ))}
        </div>
    )
}
