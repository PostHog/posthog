import posthog from 'posthog-js'
import { useEffect, useMemo, useRef, useState } from 'react'

import { IconLock } from '@posthog/icons'
import { LemonButton, LemonCheckbox, LemonInput, LemonModal, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { ColumnSensitivity, ExternalDataSourceSchema, SchemaAvailableColumn } from '~/types'

const SENSITIVITY_LABELS: Record<ColumnSensitivity, string> = {
    email: 'Email',
    phone: 'Phone',
    name: 'Name',
    address: 'Address',
    date_of_birth: 'Date of birth',
    ip_address: 'IP address',
    token: 'Token',
    secret: 'Secret',
    card_number: 'Card number',
}

// Unifies the existing-source schema and the wizard's pre-creation sync schema so
// both can drive the picker without coupling it to either concrete type.
export interface ColumnSelectionTarget {
    id: string
    name?: string
    enabled_columns?: string[] | null
    masked_columns?: string[] | null
    primary_key_columns?: string[] | null
    /** The key discovery found, which a sync merges on when no key is stored. */
    detected_primary_keys?: string[] | null
    incremental_field?: string | null
    available_columns?: SchemaAvailableColumn[]
    revenue_analytics_protected_columns?: string[]
    required_columns?: string[]
}

interface ColumnSelectionPickerProps {
    schema: ColumnSelectionTarget | null
    onSave?: (enabledColumns: string[] | null) => void
    onCancel?: () => void
    hideActions?: boolean
    /** Fires on every edit, so a parent can drive saving with its own button. */
    onChange?: (enabledColumns: string[] | null) => void
    /** Show a mask toggle on each column. */
    enableMasking?: boolean
    onMaskedChange?: (maskedColumns: string[]) => void
}

interface ColumnSelectionModalProps {
    isOpen: boolean
    schema: ExternalDataSourceSchema | null
    onClose: () => void
    onSave: (enabledColumns: string[] | null) => void
}

interface UseColumnSelectionResult {
    selected: Set<string> | null
    filter: string
    setFilter: (value: string) => void
    setSyncAll: () => void
    toggleColumn: (name: string, checked: boolean) => void
    isAlwaysRetained: (name: string) => boolean
    isChecked: (name: string) => boolean
    isMasked: (name: string) => boolean
    isMaskable: (name: string) => boolean
    isSyncKey: (name: string) => boolean
    toggleMask: (name: string) => void
    missingMasked: string[]
    /** The schema whose saved selection and masks the state holds, once the reset effect has run. */
    loadedSchemaId: string | null
    suggestedColumns: string[]
    maskSuggested: () => void
    persistedSelection: () => string[] | null
    available: SchemaAvailableColumn[]
    primaryKeys: Set<string>
    incrementalField: string | null | undefined
    revenueAnalyticsProtected: Set<string>
    requiredColumns: Set<string>
    filteredColumns: SchemaAvailableColumn[]
}

function useColumnSelection(
    schema: ColumnSelectionTarget | null,
    onChange?: (enabledColumns: string[] | null) => void,
    onMaskedChange?: (maskedColumns: string[]) => void
): UseColumnSelectionResult {
    const available = schema?.available_columns ?? []
    const primaryKeys = useMemo(() => new Set(schema?.primary_key_columns ?? []), [schema?.primary_key_columns])
    const incrementalField = schema?.incremental_field
    const revenueAnalyticsProtected = useMemo(
        () => new Set(schema?.revenue_analytics_protected_columns ?? []),
        [schema?.revenue_analytics_protected_columns]
    )
    const requiredColumns = useMemo(() => new Set(schema?.required_columns ?? []), [schema?.required_columns])

    const [selected, setSelected] = useState<Set<string> | null>(null)
    const [masked, setMasked] = useState<Set<string>>(new Set())
    const [filter, setFilter] = useState('')
    const [loadedSchemaId, setLoadedSchemaId] = useState<string | null>(null)

    useEffect(() => {
        const current = schema?.enabled_columns
        setSelected(Array.isArray(current) ? new Set(current) : null)
        setMasked(new Set(schema?.masked_columns ?? []))
        setFilter('')
        setLoadedSchemaId(schema?.id ?? null)
        // Stable serialized key: the array ref changes on every poll even with identical contents,
        // which would otherwise wipe out in-progress edits.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [schema?.id, schema?.enabled_columns?.join('\0') ?? null, schema?.masked_columns?.join('\0') ?? null])

    const isAlwaysRetained = (name: string): boolean =>
        primaryKeys.has(name) ||
        name === incrementalField ||
        revenueAnalyticsProtected.has(name) ||
        requiredColumns.has(name)

    const isChecked = (name: string): boolean => {
        if (isAlwaysRetained(name)) {
            return true
        }
        if (selected === null) {
            return true
        }
        return selected.has(name)
    }

    // PKs, incremental, and Revenue analytics required columns are always synced, so include
    // them explicitly to keep the persisted list legible (e.g. ["id"] rather than []).
    const computePersisted = (sel: Set<string> | null): string[] | null => {
        if (sel === null) {
            return null
        }
        const result = new Set(sel)
        primaryKeys.forEach((pk) => result.add(pk))
        if (incrementalField) {
            result.add(incrementalField)
        }
        const availableNames = new Set(available.map((c) => c.name))
        revenueAnalyticsProtected.forEach((col) => {
            if (availableNames.size === 0 || availableNames.has(col)) {
                result.add(col)
            }
        })
        requiredColumns.forEach((col) => {
            if (availableNames.size === 0 || availableNames.has(col)) {
                result.add(col)
            }
        })
        return Array.from(result)
    }

    const commit = (next: Set<string> | null): void => {
        setSelected(next)
        onChange?.(computePersisted(next))
    }

    const toggleColumn = (name: string, checked: boolean): void => {
        if (isAlwaysRetained(name)) {
            return
        }
        const baseline = selected ?? new Set(available.map((c) => c.name))
        const next = new Set(baseline)
        if (checked) {
            next.add(name)
        } else {
            next.delete(name)
        }
        commit(next)
    }

    const commitMaskedSet = (next: Set<string>): void => {
        setMasked(next)
        onMaskedChange?.(Array.from(next))
    }

    const commitMasked = (name: string, shouldMask: boolean): void => {
        const next = new Set(masked)
        if (shouldMask) {
            next.add(name)
        } else {
            next.delete(name)
        }
        commitMaskedSet(next)
    }

    const isMasked = (name: string): boolean => masked.has(name)

    // Mirrors the server: without a stored key, a sync merges on the detected key, else on `id`.
    const syncKeys = useMemo(() => {
        if (schema?.primary_key_columns?.length) {
            return new Set(schema.primary_key_columns)
        }
        if (schema?.detected_primary_keys?.length) {
            return new Set(schema.detected_primary_keys)
        }
        const idColumn = (schema?.available_columns ?? []).find((column) => column.name.toLowerCase() === 'id')
        return new Set(idColumn ? [idColumn.name] : [])
    }, [schema?.primary_key_columns, schema?.detected_primary_keys, schema?.available_columns])

    const isSyncKey = (name: string): boolean => syncKeys.has(name)

    // A hashed primary key breaks merges and a hashed incremental field cannot order rows.
    const isMaskable = (name: string): boolean => isChecked(name) && !isAlwaysRetained(name) && !isSyncKey(name)

    // A masked column can disappear from the source, and the mask must stay removable.
    const missingMasked = Array.from(masked).filter((name) => !available.some((column) => column.name === name))

    // A column masked before it became a key can still be unmasked, so the rejected save can be fixed.
    const toggleMask = (name: string): void => {
        if (masked.has(name)) {
            commitMasked(name, false)
        } else if (isMaskable(name)) {
            commitMasked(name, true)
        }
    }

    // Keys and the incremental field are never suggested, because a hashed value can't be merged or ordered on.
    const suggestedColumns = available
        .filter((column) => column.sensitivity && !masked.has(column.name) && isMaskable(column.name))
        .map((column) => column.name)

    const maskSuggested = (): void => commitMaskedSet(new Set([...masked, ...suggestedColumns]))

    const setSyncAll = (): void => commit(null)

    const filteredColumns = useMemo(() => {
        const term = filter.trim().toLowerCase()
        if (!term) {
            return available
        }
        return available.filter(
            (column) =>
                column.name.toLowerCase().includes(term) || (column.hogql_name?.toLowerCase().includes(term) ?? false)
        )
    }, [available, filter])

    const persistedSelection = (): string[] | null => computePersisted(selected)

    return {
        selected,
        filter,
        setFilter,
        setSyncAll,
        toggleColumn,
        isAlwaysRetained,
        isChecked,
        isMasked,
        isMaskable,
        isSyncKey,
        toggleMask,
        missingMasked,
        loadedSchemaId,
        suggestedColumns,
        maskSuggested,
        persistedSelection,
        available,
        primaryKeys,
        incrementalField,
        revenueAnalyticsProtected,
        requiredColumns,
        filteredColumns,
    }
}

function SensitivityChip({ sensitivity }: { sensitivity: ColumnSensitivity | null }): JSX.Element | null {
    if (!sensitivity) {
        return null
    }
    return (
        <Tooltip title="This column's name suggests personal or secret data.">
            <LemonTag size="small" type="caution">
                {SENSITIVITY_LABELS[sensitivity]}
            </LemonTag>
        </Tooltip>
    )
}

function MaskSuggestedColumnsBar({ count, onMask }: { count: number; onMask: () => void }): JSX.Element | null {
    if (count === 0) {
        return null
    }
    return (
        <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs text-secondary">
                {count === 1
                    ? '1 column looks like personal or secret data.'
                    : `${count} columns look like personal or secret data.`}
            </span>
            <LemonButton
                size="small"
                type="secondary"
                icon={<IconLock />}
                onClick={onMask}
                data-attr="schema-mask-suggested-columns"
            >
                Mask suggested columns
            </LemonButton>
        </div>
    )
}

export function ColumnSelectionPicker({
    schema,
    onSave,
    onCancel,
    hideActions,
    onChange,
    enableMasking,
    onMaskedChange,
}: ColumnSelectionPickerProps): JSX.Element {
    const {
        filter,
        setFilter,
        setSyncAll,
        toggleColumn,
        isAlwaysRetained,
        isChecked,
        isMasked,
        isMaskable,
        isSyncKey,
        toggleMask,
        missingMasked,
        loadedSchemaId,
        suggestedColumns,
        maskSuggested,
        persistedSelection,
        available,
        primaryKeys,
        incrementalField,
        revenueAnalyticsProtected,
        requiredColumns,
        filteredColumns,
    } = useColumnSelection(schema, onChange, onMaskedChange)
    const suggestSensitive = useFeatureFlag('WAREHOUSE_COLUMN_SENSITIVITY') && !!enableMasking
    const chipFor = (column: SchemaAvailableColumn): ColumnSensitivity | null =>
        suggestSensitive && isMaskable(column.name) ? (column.sensitivity ?? null) : null
    const suggestedCount = suggestSensitive ? suggestedColumns.length : 0

    // Once per schema: later edits change the count but are not a new suggestion.
    const reportedSchemaId = useRef<string | null>(null)
    useEffect(() => {
        if (suggestedCount > 0 && schema && loadedSchemaId === schema.id && reportedSchemaId.current !== schema.id) {
            reportedSchemaId.current = schema.id
            posthog.capture('warehouse column sensitivity suggested', { suggested_count: suggestedCount })
        }
    }, [schema, suggestedCount, loadedSchemaId])

    const onMaskSuggested = (): void => {
        posthog.capture('warehouse suggested columns masked', { masked_count: suggestedColumns.length })
        maskSuggested()
    }

    return (
        <div className="flex flex-col gap-2">
            <LemonInput type="search" placeholder="Filter columns" size="small" value={filter} onChange={setFilter} />
            <MaskSuggestedColumnsBar count={suggestedCount} onMask={onMaskSuggested} />
            <div className="max-h-96 overflow-y-auto border rounded">
                {available.length === 0 && (
                    <div className="text-center text-muted-alt py-6 text-sm">
                        No columns discovered yet. Run "Pull new schemas" on the source's Schemas tab first.
                    </div>
                )}
                {filteredColumns.map((column) => {
                    const retained = isAlwaysRetained(column.name)
                    const isKeyOrIncremental = primaryKeys.has(column.name) || column.name === incrementalField
                    const isRevenueAnalytics = !isKeyOrIncremental && revenueAnalyticsProtected.has(column.name)
                    const isConnectorRequired =
                        !isKeyOrIncremental && !isRevenueAnalytics && requiredColumns.has(column.name)
                    const retainedLabel = primaryKeys.has(column.name)
                        ? 'primary key'
                        : column.name === incrementalField
                          ? 'incremental field'
                          : isRevenueAnalytics
                            ? 'Revenue analytics'
                            : 'required'
                    const checkbox = (
                        <LemonCheckbox
                            checked={isChecked(column.name)}
                            disabled={retained}
                            onChange={(checked) => toggleColumn(column.name, checked)}
                            label={
                                <div className="flex flex-wrap items-center gap-2">
                                    <code>{column.name}</code>
                                    {column.hogql_name && column.hogql_name !== column.name && (
                                        <span className="text-xs text-muted-alt">({column.hogql_name})</span>
                                    )}
                                    {column.data_type && (
                                        <span className="text-xs text-muted-alt">{column.data_type}</span>
                                    )}
                                    {retained && <span className="text-xs text-muted">{retainedLabel}</span>}
                                </div>
                            }
                        />
                    )
                    return (
                        <div key={column.name} className="flex items-center justify-between gap-2 px-3 py-1">
                            {retained ? (
                                <Tooltip
                                    title={
                                        isRevenueAnalytics
                                            ? 'Always synced. Required by Revenue analytics while it is enabled on this source.'
                                            : 'Always synced — required for merges or incremental tracking.'
                                    }
                                >
                                    <div>{checkbox}</div>
                                </Tooltip>
                            ) : (
                                checkbox
                            )}
                            {enableMasking && (
                                <div className="flex shrink-0 items-center gap-2">
                                    <SensitivityChip sensitivity={chipFor(column)} />
                                    {isMasked(column.name) ? (
                                        <LemonButton
                                            size="xsmall"
                                            type="tertiary"
                                            icon={<IconLock />}
                                            onClick={() => toggleMask(column.name)}
                                            tooltip="This column syncs as a one-way hash. Click to unmask it and sync its real values again."
                                            data-attr="schema-column-unmask"
                                        >
                                            Masked
                                        </LemonButton>
                                    ) : (
                                        <LemonButton
                                            size="xsmall"
                                            type="secondary"
                                            onClick={() => toggleMask(column.name)}
                                            tooltip="Replace this column's values with a one-way hash when syncing. Use it for passwords and personal data. A masked column no longer matches the same values in tables where it isn't masked."
                                            disabledReason={
                                                isMaskable(column.name)
                                                    ? undefined
                                                    : isKeyOrIncremental || isSyncKey(column.name)
                                                      ? "Primary key and incremental columns can't be masked"
                                                      : isRevenueAnalytics
                                                        ? "Required by Revenue analytics and can't be masked"
                                                        : isConnectorRequired
                                                          ? "Required for syncing and can't be masked"
                                                          : 'Only synced columns can be masked'
                                            }
                                            data-attr="schema-column-mask"
                                        >
                                            Mask
                                        </LemonButton>
                                    )}
                                </div>
                            )}
                        </div>
                    )
                })}
                {filteredColumns.length === 0 && available.length > 0 && (
                    <div className="text-center text-muted-alt py-6 text-sm">No columns match.</div>
                )}
                {enableMasking &&
                    missingMasked.map((name) => (
                        <div key={name} className="flex items-center justify-between gap-2 px-3 py-1">
                            <div className="flex items-center gap-2">
                                <code>{name}</code>
                                <span className="text-xs text-muted-alt">no longer in the source</span>
                            </div>
                            <LemonButton
                                size="xsmall"
                                type="tertiary"
                                icon={<IconLock />}
                                onClick={() => toggleMask(name)}
                                tooltip="This column is no longer in the source. Click to remove its mask."
                                data-attr="schema-column-unmask-missing"
                            >
                                Masked
                            </LemonButton>
                        </div>
                    ))}
            </div>
            {!hideActions && (
                <div className="flex items-center justify-between gap-2 mt-2">
                    <LemonButton type="tertiary" onClick={setSyncAll}>
                        Reset to sync all columns
                    </LemonButton>
                    <div className="flex gap-2">
                        {onCancel && (
                            <LemonButton type="secondary" onClick={onCancel}>
                                Cancel
                            </LemonButton>
                        )}
                        <LemonButton
                            type="primary"
                            onClick={() => onSave?.(persistedSelection())}
                            disabledReason={
                                available.length === 0
                                    ? 'No columns discovered'
                                    : persistedSelection()?.length === 0
                                      ? 'Select at least one column to sync'
                                      : undefined
                            }
                        >
                            Save
                        </LemonButton>
                    </div>
                </div>
            )}
        </div>
    )
}

export function ColumnSelectionModal({ isOpen, schema, onClose, onSave }: ColumnSelectionModalProps): JSX.Element {
    return (
        <LemonModal
            isOpen={isOpen}
            onClose={onClose}
            title={`Select columns to sync — ${schema?.name ?? ''}`}
            description="Primary-key and incremental columns are always synced and cannot be unchecked."
        >
            <div className="min-w-[420px]">
                <ColumnSelectionPicker schema={schema} onSave={onSave} onCancel={onClose} />
            </div>
        </LemonModal>
    )
}
