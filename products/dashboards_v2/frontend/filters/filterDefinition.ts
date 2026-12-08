import type { ComponentType } from 'react'

import type { DashboardFilter, SavedFilter } from '../dashboard/document/dashboardTypes'
import type { FilterSpec } from './filterSpec'

export const INCOMPLETE_LABEL = 'Pick a value'

export function summarizeValues(values: string[]): string {
    return values.length > 1 ? `${values[0]} +${values.length - 1}` : (values[0] ?? '')
}

export type FilterControlProps<Config = unknown, Value = unknown> = {
    filter: DashboardFilter<Config>
    value: Value | undefined
    onChange: (value: Value | undefined) => void
    /** Set on a filter the person just added, so its picker opens and picking a value is the next step. */
    defaultOpen?: boolean
    /** The filter's own actions, such as Edit and Remove, which the control shows below its values. */
    actions?: FilterAction[]
}

export type FilterAction = { key: string; label: string; dataAttr: string; onSelect: () => void; destructive?: boolean }

export type FilterDefinition<Config = unknown, Value = unknown> = FilterSpec<Config> & {
    Control: ComponentType<FilterControlProps<Config, Value>>
    Picker?: ComponentType<FilterPickerProps<Config, Value>>
    /** Edits a filter's settings, such as a variable's options. Left out, a filter's settings can't be changed. */
    Editor?: ComponentType<FilterEditorProps<Config>>
}

export type FilterEditorProps<Config = unknown> = {
    filter: DashboardFilter<Config>
    /** The dashboard's other filters, so an editor can refuse a change that clashes with one. */
    others: SavedFilter[]
    onSave: (change: { label?: string; config: Config }) => void
    onCancel: () => void
}

export type FilterPickerProps<Config = unknown, Value = unknown> = {
    /** The dashboard's filters, so a picker can refuse one that clashes, such as a variable name in use. */
    filters: SavedFilter[]
    /** `value` is set when the person also picked a value in the picker, so the new filter applies at once. */
    onPick: (filter: Omit<DashboardFilter<Config>, 'id'>, value?: Value) => void
    onClose: () => void
}

/**
 * Puts a kind of filter with its own config and value types into a list of kinds. A filter is rendered only with the
 * definition of its own type, so the control always gets the config and value it declares.
 */
export function defineFilter<Config, Value>(definition: FilterDefinition<Config, Value>): FilterDefinition {
    return definition as unknown as FilterDefinition
}
