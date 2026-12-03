import { IconPlus } from '@posthog/icons'
import { Button, Heading, Separator, Text } from '@posthog/quill'

import type { NotebookBlockNode } from 'lib/components/MarkdownNotebook/types'
import { AnalyticsSearchInput } from 'scenes/analytics/AnalyticsSearchInput'
import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'

import { appCellTitle } from './notebookAppLayout'
import type { NotebookAppPaletteActions } from './NotebookAppPalette'

export function QuillNotebookAppPalette({
    cells,
    matchingCells,
    variables,
    search,
    setSearch,
    actions,
}: {
    cells: NotebookBlockNode[]
    matchingCells: NotebookBlockNode[]
    variables: NotebookVariable[]
    search: string
    setSearch: (search: string) => void
    actions: NotebookAppPaletteActions
}): JSX.Element {
    return (
        <aside
            data-quill
            className="NotebookAppBuilder__palette flex flex-col gap-3 rounded-lg border border-border bg-card p-3 text-card-foreground"
            aria-label="App components"
        >
            <Heading size="sm" render={<h3 className="m-0" />}>
                Components
            </Heading>
            <div className="flex flex-wrap gap-2">
                <Button variant="outline" onClick={actions.addText} data-attr="notebook-app-add-text">
                    <IconPlus />
                    Text
                </Button>
                <Button variant="outline" onClick={actions.addDivider} data-attr="notebook-app-add-divider">
                    <IconPlus />
                    Divider
                </Button>
            </div>
            <Separator />
            <section className="flex flex-col gap-1">
                <Heading size="sm" render={<h4 className="m-0" />}>
                    Notebook inputs
                </Heading>
                {variables.length ? (
                    variables.map((variable) => (
                        <Button
                            key={variable.name}
                            size="row"
                            onClick={() => actions.addInput(variable.name)}
                            data-attr="notebook-app-add-input"
                        >
                            <IconPlus />
                            <span className="truncate">{variable.name}</span>
                        </Button>
                    ))
                ) : (
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        Add variables in the notebook to create text, number, date, checkbox, dropdown, and slider
                        inputs.
                    </Text>
                )}
            </section>
            <Separator />
            <section className="flex flex-col gap-2">
                <Heading size="sm" render={<h4 className="m-0" />}>
                    Notebook cells
                </Heading>
                <AnalyticsSearchInput
                    value={search}
                    onChange={setSearch}
                    label="Find a cell"
                    placeholder="Find a cell"
                    dataAttr="notebook-app-find-cell"
                    className="w-full"
                />
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    Charts, tables, images, and widgets stay linked to their source cells.
                </Text>
                <div className="flex max-h-96 flex-col overflow-y-auto scroll-mask-y-4 scroll-py-4">
                    {matchingCells.map((cell) => (
                        <Button
                            key={cell.id}
                            size="row"
                            onClick={() => actions.addCell(cell.id)}
                            data-attr="notebook-app-add-cell"
                        >
                            <IconPlus />
                            <span className="truncate">{appCellTitle(cell)}</span>
                        </Button>
                    ))}
                    {!matchingCells.length && (
                        <Text size="xs" variant="muted" render={<p className="m-0" />}>
                            No matching cells. Add content in the notebook first.
                        </Text>
                    )}
                </div>
                <Button
                    variant="outline"
                    onClick={actions.useNotebook}
                    disabledReason={!cells.length ? 'Add notebook cells first' : undefined}
                    data-attr="notebook-app-use-notebook"
                >
                    Use notebook layout
                </Button>
            </section>
        </aside>
    )
}
