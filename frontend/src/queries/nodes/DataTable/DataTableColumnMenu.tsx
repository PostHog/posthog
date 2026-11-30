import { Fragment } from 'react'

import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { TaxonomicPopover } from 'lib/components/TaxonomicPopover/TaxonomicPopover'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonDivider } from 'lib/lemon-ui/LemonDivider'

import { DataTableColumnMenu as DataTableColumnMenuModel } from '~/queries/nodes/DataTable/buildDataTableColumnMenu'
import { AnyDataNode } from '~/queries/schema/schema-general'

/** The Lemon table's column header menu. */
export function DataTableColumnMenu({
    menu,
    groupTypes,
    metadataSource,
}: {
    menu: DataTableColumnMenuModel
    groupTypes: TaxonomicFilterGroupType[]
    metadataSource: AnyDataNode
}): JSX.Element {
    return (
        <>
            <div className="px-2 py-1 max-w-md">
                <div className="font-mono font-bold truncate">{menu.title}</div>
                {menu.expression !== undefined && <div className="font-mono truncate">{menu.expression}</div>}
            </div>
            {menu.groups.map((group, groupIndex) => (
                <Fragment key={groupIndex}>
                    <LemonDivider />
                    {group.map((item) =>
                        item.kind === 'action' ? (
                            <LemonButton
                                key={item.label}
                                fullWidth
                                status={item.danger ? 'danger' : undefined}
                                data-attr={item.dataAttr}
                                onClick={item.onClick}
                            >
                                {item.label}
                            </LemonButton>
                        ) : (
                            <TaxonomicPopover
                                key={item.label}
                                groupType={groupTypes[0]}
                                value={item.value}
                                groupTypes={groupTypes}
                                metadataSource={metadataSource}
                                renderValue={item.value ? () => <>{item.label}</> : undefined}
                                placeholder={item.value ? undefined : <span className="not-italic">{item.label}</span>}
                                data-attr={item.dataAttr}
                                type="tertiary"
                                fullWidth
                                selectingKeyOnly={item.selectingKeyOnly}
                                onChange={(value, groupType) => item.onChange(value, groupType)}
                            />
                        )
                    )}
                </Fragment>
            ))}
        </>
    )
}
