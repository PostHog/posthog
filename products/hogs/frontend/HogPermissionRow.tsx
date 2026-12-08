import './hogKnowledge.scss'

import { IconLock } from '@posthog/icons'
import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import type { HogPermissionRowApi, HogPermissionValueEnumApi } from './generated/api.schemas'
import { PERMISSION_VALUES, permissionValue } from './hogPermissionValues'

export function HogPermissionRow({
    row,
    value,
    quiet,
    note,
    lockedReason,
    askOffReason,
    selected,
    disabled,
    onChange,
}: {
    row: HogPermissionRowApi
    value: HogPermissionValueEnumApi
    quiet: boolean
    note: string | null
    lockedReason: string | null
    askOffReason: string | null
    selected: boolean
    disabled: boolean
    onChange: (value: HogPermissionValueEnumApi) => void
}): JSX.Element {
    const labelId = `hogs-permission-${row.key}`
    const offReason = (option: HogPermissionValueEnumApi): string | null => (option === 'Ask' ? askOffReason : null)
    const choose = (next: string[]): void => {
        const choice = permissionValue(next[0] ?? '') ?? (quiet ? value : undefined)
        const changes = choice !== value || quiet
        if (choice && changes) {
            onChange(choice)
        }
    }
    return (
        <div
            className="HogsListRow HogsPermissionRow"
            id={row.key}
            data-selected={selected || undefined}
            data-quiet={quiet || undefined}
        >
            <div className="HogsListRow__head">
                <span className="HogsKnowledgeRow__body">
                    <span id={labelId} className="HogsKnowledgeRow__text">
                        {row.label}
                    </span>
                    {lockedReason && (
                        <span className="HogsKnowledgeRow__meta HogsPermissionRow__lock">
                            <IconLock aria-hidden />
                            {lockedReason}
                        </span>
                    )}
                    {note && <span className="HogsKnowledgeRow__meta">{note}</span>}
                </span>
                <ToggleGroup
                    aria-labelledby={labelId}
                    className="HogsPermissionRow__control"
                    value={[value]}
                    onValueChange={choose}
                >
                    {PERMISSION_VALUES.map((option) => (
                        <ToggleGroupItem
                            key={option}
                            value={option}
                            disabled={disabled || !!lockedReason}
                            disabledReason={offReason(option)}
                            data-attr={`hogs-permission-${option.toLowerCase()}`}
                        >
                            {option}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
            </div>
        </div>
    )
}
