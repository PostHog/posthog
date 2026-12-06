import { type CSSProperties, type ReactNode, useRef } from 'react'

import { IconPlus } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { getColumnWidth, NotebookColumnsGroup } from './columnLayout'
import type { MarkdownNotebookVisualGroup } from './documentModel'
import { NotebookColumnsSettings } from './NotebookColumnsSettings'
import type { NotebookMode } from './types'

export function NotebookColumns({
    group,
    mode,
    renderGroup,
    onCountChange,
    onWidthsChange,
    onRemoveLayout,
    onAddBlock,
}: {
    group: NotebookColumnsGroup
    mode: NotebookMode
    renderGroup: (group: MarkdownNotebookVisualGroup) => ReactNode
    onCountChange: (count: number) => void
    onWidthsChange: (widths: number[]) => void
    onRemoveLayout: () => void
    onAddBlock: (boundaryIndex: number) => void
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const toolbarRef = useRef<HTMLDivElement>(null)
    const widths = group.columns.map((column) => getColumnWidth(column.start.node.props))
    const onEqualWidths = (): void => onWidthsChange(widths.map(() => 1))
    const onColumnWidthChange = (index: number, width: number): void =>
        onWidthsChange(widths.map((current, i) => (i === index ? width : current)))
    return (
        <section className="MarkdownNotebook__columns" aria-label="Notebook columns">
            {mode === 'edit' && (
                <div className="MarkdownNotebook__columns-toolbar" contentEditable={false} ref={toolbarRef}>
                    <NotebookColumnsSettings
                        toolbarRef={toolbarRef}
                        columnKeys={group.columns.map((column) => column.start.key)}
                        widths={widths}
                        onCountChange={onCountChange}
                        onEqualWidths={onEqualWidths}
                        onColumnWidthChange={onColumnWidthChange}
                        onRemoveLayout={onRemoveLayout}
                    />
                </div>
            )}
            <div
                className="MarkdownNotebook__columns-grid"
                style={
                    {
                        '--notebook-column-tracks': widths.map((width) => `minmax(0, ${width}fr)`).join(' '),
                    } as CSSProperties
                }
            >
                {group.columns.map((column) => (
                    <div className="MarkdownNotebook__column" key={column.start.key}>
                        {column.groups.map(renderGroup)}
                        {mode === 'edit' && column.groups.length === 0 && (
                            <div contentEditable={false}>
                                {quillSurface ? (
                                    <Button
                                        onClick={() => onAddBlock(column.end.index)}
                                        data-attr="notebook-column-add-block"
                                    >
                                        <IconPlus />
                                        Add text or chart
                                    </Button>
                                ) : (
                                    <LemonButton
                                        size="small"
                                        onClick={() => onAddBlock(column.end.index)}
                                        data-attr="notebook-column-add-block"
                                    >
                                        Add text or chart
                                    </LemonButton>
                                )}
                            </div>
                        )}
                    </div>
                ))}
            </div>
        </section>
    )
}
