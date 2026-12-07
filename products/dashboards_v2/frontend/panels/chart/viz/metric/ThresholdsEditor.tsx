import './ThresholdsEditor.css'

import { useState } from 'react'

import { IconPlus, IconX } from '@posthog/icons'
import { Button, Input, Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import type { OptionEditorProps } from '../../vizTypes'
import { THRESHOLD_COLORS, THRESHOLD_COLOR_NAMES, type Threshold, thresholdsSchema } from './metricSpec'

type Row = { id: number; above: string; color: Threshold['color'] }

let nextRowId = 0

const COLOR_LABELS: Record<Threshold['color'], string> = { green: 'Green', yellow: 'Yellow', red: 'Red' }
const COLOR_ITEMS = THRESHOLD_COLOR_NAMES.map((color) => ({ value: color, label: COLOR_LABELS[color] }))

function ColorLabel({ color }: { color: Threshold['color'] }): JSX.Element {
    return (
        <span className="ThresholdsEditor__colorLabel">
            <span className="ThresholdsEditor__dot" style={{ background: THRESHOLD_COLORS[color] }} />
            {COLOR_LABELS[color]}
        </span>
    )
}

/** A row whose number isn't valid yet stays in the form and out of the saved options. */
export function ThresholdsEditor({ value, onChange, disabledReason }: OptionEditorProps<Threshold[]>): JSX.Element {
    const [rows, setRows] = useState<Row[]>(() =>
        (thresholdsSchema.safeParse(value).data ?? []).map(({ above, color }) => ({
            id: nextRowId++,
            above: String(above),
            color,
        }))
    )
    const commit = (next: Row[]): void => {
        const valid = next
            .filter((row) => row.above.trim() !== '' && Number.isFinite(Number(row.above)))
            .map((row) => ({ above: Number(row.above), color: row.color }))
        onChange(valid.length > 0 ? valid : undefined)
    }
    const update = (next: Row[]): void => {
        setRows(next)
        commit(next)
    }
    const patch = (id: number, change: Partial<Row>): Row[] =>
        rows.map((row) => (row.id === id ? { ...row, ...change } : row))
    const disabled = !!disabledReason
    // Each color marks one band, so a color is used once.
    const unused = THRESHOLD_COLOR_NAMES.find((color) => !rows.some((row) => row.color === color))

    return (
        <div className="ThresholdsEditor">
            {rows.map((row) => (
                <div key={row.id} className="ThresholdsEditor__row">
                    <Select
                        items={COLOR_ITEMS}
                        value={row.color}
                        disabled={disabled}
                        onValueChange={(color) =>
                            color && update(patch(row.id, { color: color as Threshold['color'] }))
                        }
                    >
                        <SelectTrigger size="sm" aria-label="Threshold color" className="ThresholdsEditor__color">
                            <SelectValue>{(color: Threshold['color']) => <ColorLabel color={color} />}</SelectValue>
                        </SelectTrigger>
                        <SelectContent>
                            {THRESHOLD_COLOR_NAMES.map((color) => (
                                <SelectItem
                                    key={color}
                                    value={color}
                                    disabled={color !== row.color && rows.some((other) => other.color === color)}
                                >
                                    <ColorLabel color={color} />
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                    <span className="ThresholdsEditor__gt">&gt;</span>
                    <Input
                        size="sm"
                        type="number"
                        aria-label="Threshold value"
                        className="ThresholdsEditor__input"
                        disabled={disabled}
                        value={row.above}
                        // Saved on blur so typing a number doesn't save the board once per keystroke.
                        onChange={(event) => setRows(patch(row.id, { above: event.target.value }))}
                        onBlur={() => commit(rows)}
                    />
                    <Button
                        size="icon-sm"
                        variant="default"
                        aria-label="Remove threshold"
                        tooltip="Remove threshold"
                        disabledReason={disabledReason ?? undefined}
                        onClick={() => update(rows.filter((other) => other.id !== row.id))}
                    >
                        <IconX />
                    </Button>
                </div>
            ))}
            <Button
                size="sm"
                variant="default"
                className="ThresholdsEditor__add"
                data-attr="dashboard-v2-chart-threshold-add"
                disabledReason={disabledReason ?? (unused ? undefined : 'Each color is already used')}
                onClick={() => unused && update([...rows, { id: nextRowId++, above: '', color: unused }])}
            >
                <IconPlus />
                Add
            </Button>
        </div>
    )
}
