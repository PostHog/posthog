import { type CSSProperties, type ReactNode, useRef, useState } from 'react'

import { IconColumns, IconPlus } from '@posthog/icons'
import { LemonButton, LemonSegmentedButton, Popover } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { getColumnWidth, NotebookColumnsGroup } from './columnLayout'
import type { MarkdownNotebookVisualGroup } from './documentModel'
import { QuillNotebookColumnsSettings } from './QuillNotebookColumnsSettings'
import type { NotebookMode } from './types'

export type NotebookColumnsSettingsProps = {
    columnKeys: string[]
    widths: number[]
    countOptions: { value: number; label: string; dataAttr: string }[]
    onCountChange: (count: number) => void
    onEqualWidths: () => void
    onColumnWidthChange: (index: number, width: number) => void
    onRemoveLayout: () => void
}

const COLUMN_COUNT_OPTIONS = [2, 3, 4].map((count) => ({
    value: count,
    label: `${count} columns`,
    dataAttr: `notebook-columns-count-${count}`,
}))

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
    const [settingsOpen, setSettingsOpen] = useState(false)
    const toolbarRef = useRef<HTMLDivElement>(null)
    const widths = group.columns.map((column) => getColumnWidth(column.start.node.props))
    const onEqualWidths = (): void => onWidthsChange(widths.map(() => 1))
    const onColumnWidthChange = (index: number, width: number): void =>
        onWidthsChange(widths.map((current, i) => (i === index ? width : current)))
    return (
        <section className="MarkdownNotebook__columns" aria-label="Notebook columns">
            {mode === 'edit' && (
                <div className="MarkdownNotebook__columns-toolbar" contentEditable={false} ref={toolbarRef}>
                    {quillSurface ? (
                        <QuillNotebookColumnsSettings
                            columnKeys={group.columns.map((column) => column.start.key)}
                            widths={widths}
                            countOptions={COLUMN_COUNT_OPTIONS}
                            onCountChange={onCountChange}
                            onEqualWidths={onEqualWidths}
                            onColumnWidthChange={onColumnWidthChange}
                            onRemoveLayout={onRemoveLayout}
                        />
                    ) : (
                        <Popover
                            visible={settingsOpen}
                            additionalRefs={[toolbarRef]}
                            onClickOutside={() => setSettingsOpen(false)}
                            placement="bottom-end"
                            overlay={
                                <div
                                    className="MarkdownNotebook__columns-settings"
                                    contentEditable={false}
                                    onKeyDown={(event) => {
                                        if (event.key === 'Escape') {
                                            setSettingsOpen(false)
                                        }
                                    }}
                                >
                                    <span className="font-semibold">Column layout</span>
                                    <LemonSegmentedButton
                                        size="small"
                                        fullWidth
                                        value={group.columns.length}
                                        options={COLUMN_COUNT_OPTIONS.map((option) => ({
                                            value: option.value,
                                            label: option.label,
                                            'data-attr': option.dataAttr,
                                        }))}
                                        onChange={onCountChange}
                                    />
                                    <div className="flex items-center justify-between">
                                        <span className="font-semibold">Relative widths</span>
                                        <LemonButton
                                            size="xsmall"
                                            onClick={onEqualWidths}
                                            data-attr="notebook-columns-equal-widths"
                                        >
                                            Equal widths
                                        </LemonButton>
                                    </div>
                                    {group.columns.map((column, index) => (
                                        <label className="MarkdownNotebook__column-width" key={column.start.key}>
                                            <span>{`Column ${index + 1}`}</span>
                                            <input
                                                type="range"
                                                min={1}
                                                max={12}
                                                step={1}
                                                value={widths[index]}
                                                aria-label={`Column ${index + 1} width`}
                                                data-attr="notebook-column-width"
                                                onChange={(event) =>
                                                    onColumnWidthChange(index, Number(event.target.value))
                                                }
                                            />
                                            <span className="tabular-nums text-right">{`${widths[index]}×`}</span>
                                        </label>
                                    ))}
                                    <p className="text-xs text-secondary m-0">
                                        Removing columns keeps their content in the last column.
                                    </p>
                                    <div className="border-t pt-2">
                                        <LemonButton
                                            size="small"
                                            fullWidth
                                            onClick={onRemoveLayout}
                                            data-attr="notebook-columns-remove"
                                        >
                                            Remove layout, keep content
                                        </LemonButton>
                                    </div>
                                </div>
                            }
                        >
                            <LemonButton
                                size="xsmall"
                                icon={<IconColumns />}
                                onClick={() => setSettingsOpen(!settingsOpen)}
                                active={settingsOpen}
                                aria-expanded={settingsOpen}
                                aria-label="Configure columns"
                                data-attr="notebook-columns-count"
                            >
                                {`${group.columns.length} columns`}
                            </LemonButton>
                        </Popover>
                    )}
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
