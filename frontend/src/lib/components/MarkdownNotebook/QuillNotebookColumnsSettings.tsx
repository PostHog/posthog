import { IconColumns } from '@posthog/icons'
import {
    Button,
    Field,
    FieldLabel,
    Heading,
    Popover,
    PopoverContent,
    PopoverTrigger,
    Separator,
    Slider,
    Text,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import { COLUMN_COUNT_OPTIONS } from './columnLayout'
import type { NotebookColumnsSettingsProps } from './NotebookColumnsSettings'

export function QuillNotebookColumnsSettings({
    columnKeys,
    widths,
    onCountChange,
    onEqualWidths,
    onColumnWidthChange,
    onRemoveLayout,
}: NotebookColumnsSettingsProps): JSX.Element {
    return (
        <Popover>
            <PopoverTrigger render={<Button aria-label="Configure columns" data-attr="notebook-columns-count" />}>
                <IconColumns />
                {`${columnKeys.length} columns`}
            </PopoverTrigger>
            <PopoverContent align="end" className="w-80">
                <Heading size="sm" render={<h3 className="m-0" />}>
                    Column layout
                </Heading>
                <ToggleGroup
                    variant="outline"
                    aria-label="Column layout"
                    className="w-full"
                    value={[String(columnKeys.length)]}
                    onValueChange={(next: string[]) => {
                        if (next[0]) {
                            onCountChange(Number(next[0]))
                        }
                    }}
                >
                    {COLUMN_COUNT_OPTIONS.map((option) => (
                        <ToggleGroupItem
                            key={option.value}
                            value={String(option.value)}
                            className="flex-1"
                            data-attr={option.dataAttr}
                        >
                            {option.label}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
                <div className="flex flex-col gap-2">
                    <div className="flex items-center justify-between gap-1">
                        <Text size="xs" weight="semibold" render={<span />}>
                            Relative widths
                        </Text>
                        <Button onClick={onEqualWidths} data-attr="notebook-columns-equal-widths">
                            Equal widths
                        </Button>
                    </div>
                    {columnKeys.map((key, index) => (
                        <Field key={key} orientation="horizontal" className="items-center gap-3">
                            <FieldLabel className="shrink-0">{`Column ${index + 1}`}</FieldLabel>
                            <Slider
                                aria-label={`Column ${index + 1} width`}
                                data-attr="notebook-column-width"
                                className="flex-1"
                                min={1}
                                max={12}
                                step={1}
                                value={widths[index]}
                                onValueChange={(value) =>
                                    onColumnWidthChange(index, Array.isArray(value) ? value[0] : value)
                                }
                            />
                            <Text size="xs" className="w-6 shrink-0 text-right tabular-nums" render={<span />}>
                                {`${widths[index]}×`}
                            </Text>
                        </Field>
                    ))}
                    <Text size="xs" variant="muted" className="m-0" render={<p />}>
                        Removing columns keeps their content in the last column.
                    </Text>
                </div>
                <Separator />
                <Button
                    variant="outline"
                    className="w-full"
                    onClick={onRemoveLayout}
                    data-attr="notebook-columns-remove"
                >
                    Remove layout, keep content
                </Button>
            </PopoverContent>
        </Popover>
    )
}
