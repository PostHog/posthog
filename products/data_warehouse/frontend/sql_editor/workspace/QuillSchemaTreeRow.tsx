import { useActions, useValues } from 'kea'

import { IconEllipsis, IconPlus } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuTrigger,
    Input,
    Skeleton,
    TreeItemActions,
    TreeItemIcon,
    TreeItemMeta,
} from '@posthog/quill'

import { TreeDataItem } from 'lib/lemon-ui/LemonTree/LemonTree'
import { TreeNodeDisplayIcon } from 'lib/lemon-ui/LemonTree/LemonTreeUtils'
import { PropertyDefinitionFilter } from 'scenes/data-warehouse/editor/sidebar/PropertyDefinitionFilter'
import { queryDatabaseLogic } from 'scenes/data-warehouse/editor/sidebar/queryDatabaseLogic'
import { QuillSchemaItemMenuItems } from 'scenes/data-warehouse/editor/sidebar/QuillSchemaItemMenuItems'
import { getFieldTypeIconComponent } from 'scenes/data-warehouse/editor/sidebar/schemaFieldTypeIcons'
import type { SchemaItemAction } from 'scenes/data-warehouse/editor/sidebar/schemaItemActions'
import { formatTraversalChain } from 'scenes/data-warehouse/editor/sidebar/schemaTreeData'
import { getTableKindLabel } from 'scenes/data-warehouse/editor/sidebar/viewKind'

import { MaterializationStatusIcon } from 'products/data_modeling/frontend/MaterializationStatusIcon'
import { TableCertificationIcon } from 'products/data_warehouse/frontend/shared/components/TableCertificationBadge'

import { SchemaRowLabel } from './SchemaRowLabel'

const ROW_COUNT_FORMAT = new Intl.NumberFormat('en', { notation: 'compact', compactDisplay: 'short' })

const formatRowCount = (count: number | undefined): string | null =>
    count ? ROW_COUNT_FORMAT.format(count).toLowerCase() : null

const SKELETON_LABEL_WIDTHS = ['w-24', 'w-32', 'w-20']

/** The logic numbers its skeleton rows at the end of their ids (`…-2/`), which picks each row's width. */
function skeletonLabelWidth(id: string): string {
    const index = Number(/-(\d+)\/$/.exec(id)?.[1] ?? 0)
    return SKELETON_LABEL_WIDTHS[index % SKELETON_LABEL_WIDTHS.length]
}

export function QuillSchemaTreeRow({
    item,
    section,
    hasChildren,
    actionGroups,
    onAddSource,
}: {
    item: TreeDataItem
    section: boolean
    hasChildren: boolean
    actionGroups: SchemaItemAction[][] | null
    onAddSource: () => void
}): JSX.Element {
    const { searchText, expandedItemIds, editingDraftId } = useValues(queryDatabaseLogic)
    const { setPropertyDefinitionSearch, renameDraft, setEditingDraft } = useActions(queryDatabaseLogic)

    if (item.type === 'loading-indicator') {
        return (
            <>
                <TreeItemIcon>
                    <Skeleton className="size-4" />
                </TreeItemIcon>
                <Skeleton className={`h-3 ${skeletonLabelWidth(item.id)}`} />
                <span className="sr-only">{item.name}</span>
            </>
        )
    }
    const record = item.record
    const isColumn = record?.type === 'column'
    const FieldIcon = isColumn ? getFieldTypeIconComponent(record?.field?.type) : null
    const columnType: string | undefined = isColumn ? record?.field?.type : undefined
    const label = typeof item.displayName === 'string' ? item.displayName : item.name
    const certification =
        record?.type === 'table'
            ? record?.table?.certification
            : record?.type === 'view'
              ? record?.certification
              : undefined
    const meta = isColumn
        ? columnType === 'field_traverser'
            ? (formatTraversalChain(record?.field?.chain) ?? columnType)
            : columnType
        : hasChildren
          ? (formatRowCount(record?.row_count) ?? getTableKindLabel(record))
          : null

    if (record?.type === 'draft' && editingDraftId === record?.id) {
        return (
            <Input
                size="sm"
                autoFocus
                defaultValue={item.name}
                aria-label="Draft name"
                className="h-6"
                onClick={(event) => event.stopPropagation()}
                onKeyDown={(event) => {
                    event.stopPropagation()
                    if (event.key === 'Enter') {
                        const name = event.currentTarget.value.trim()
                        if (name && name !== item.name) {
                            renameDraft(record.id, name)
                        }
                        setEditingDraft('')
                    } else if (event.key === 'Escape') {
                        setEditingDraft('')
                    }
                }}
                onBlur={() => setEditingDraft('')}
            />
        )
    }

    return (
        <>
            {!section ? (
                <TreeItemIcon>
                    {FieldIcon ? (
                        <FieldIcon />
                    ) : record?.type === 'view' && record.isSavedQuery ? (
                        <MaterializationStatusIcon view={record.view} />
                    ) : (
                        <TreeNodeDisplayIcon item={item} expandedItemIds={expandedItemIds} />
                    )}
                </TreeItemIcon>
            ) : null}
            <SchemaRowLabel
                item={item}
                highlight={searchText || undefined}
                className={isColumn ? 'font-mono' : undefined}
            >
                {label}
            </SchemaRowLabel>
            <TableCertificationIcon certification={certification} />
            {meta ? <TreeItemMeta>{meta}</TreeItemMeta> : null}
            {record?.type === 'property-field' ? (
                <TreeItemActions>
                    <PropertyDefinitionFilter
                        propertyDefinitionKey={record.propertyDefinitionKey}
                        propertyDefinitionSearch={record.propertyDefinitionSearch ?? ''}
                        propertyDefinitionTarget={record.propertyDefinitionTarget}
                        setPropertyDefinitionSearch={setPropertyDefinitionSearch}
                    />
                </TreeItemActions>
            ) : record?.type === 'sources' ? (
                <TreeItemActions>
                    <Button
                        size="icon-xs"
                        aria-label="Add a source"
                        tooltip="Add a source"
                        onClick={onAddSource}
                        data-attr="sql-editor-add-source"
                    >
                        <IconPlus />
                    </Button>
                </TreeItemActions>
            ) : actionGroups ? (
                <TreeItemActions>
                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={<Button size="icon-xs" aria-label={`More for ${item.name}`} tooltip="More" />}
                        >
                            <IconEllipsis />
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="start" side="right">
                            <QuillSchemaItemMenuItems groups={actionGroups} type="dropdown" />
                        </DropdownMenuContent>
                    </DropdownMenu>
                </TreeItemActions>
            ) : null}
        </>
    )
}
