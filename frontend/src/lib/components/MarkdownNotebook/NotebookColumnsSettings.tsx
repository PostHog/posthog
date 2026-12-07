import { type RefObject, useState } from 'react'

import { IconColumns } from '@posthog/icons'
import { LemonButton, LemonSegmentedButton, Popover } from '@posthog/lemon-ui'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { COLUMN_COUNT_OPTIONS } from './columnLayout'
import { QuillNotebookColumnsSettings } from './QuillNotebookColumnsSettings'

export type NotebookColumnsSettingsProps = {
    columnKeys: string[]
    widths: number[]
    onCountChange: (count: number) => void
    onEqualWidths: () => void
    onColumnWidthChange: (index: number, width: number) => void
    onRemoveLayout: () => void
}

/** The columns toolbar button and its layout popover: count, relative widths and removal. */
export function NotebookColumnsSettings({
    toolbarRef,
    ...props
}: NotebookColumnsSettingsProps & {
    /** Clicks on the surrounding toolbar don't count as outside the popover. */
    toolbarRef: RefObject<HTMLDivElement>
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const [settingsOpen, setSettingsOpen] = useState(false)

    if (quillSurface) {
        return <QuillNotebookColumnsSettings {...props} />
    }

    const { columnKeys, widths, onCountChange, onEqualWidths, onColumnWidthChange, onRemoveLayout } = props

    return (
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
                        value={columnKeys.length}
                        options={COLUMN_COUNT_OPTIONS.map((option) => ({
                            value: option.value,
                            label: option.label,
                            'data-attr': option.dataAttr,
                        }))}
                        onChange={onCountChange}
                    />
                    <div className="flex items-center justify-between">
                        <span className="font-semibold">Relative widths</span>
                        <LemonButton size="xsmall" onClick={onEqualWidths} data-attr="notebook-columns-equal-widths">
                            Equal widths
                        </LemonButton>
                    </div>
                    {columnKeys.map((key, index) => (
                        <label className="MarkdownNotebook__column-width" key={key}>
                            <span>{`Column ${index + 1}`}</span>
                            <input
                                type="range"
                                min={1}
                                max={12}
                                step={1}
                                value={widths[index]}
                                aria-label={`Column ${index + 1} width`}
                                data-attr="notebook-column-width"
                                onChange={(event) => onColumnWidthChange(index, Number(event.target.value))}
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
                {`${columnKeys.length} columns`}
            </LemonButton>
        </Popover>
    )
}
