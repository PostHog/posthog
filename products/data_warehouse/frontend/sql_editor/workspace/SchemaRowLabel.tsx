import { Tooltip, TooltipContent, TooltipTrigger, TreeItemLabel } from '@posthog/quill'

import { TreeDataItem } from 'lib/lemon-ui/LemonTree/LemonTree'
import { getSchemaItemTooltip } from 'scenes/data-warehouse/editor/sidebar/schemaTreeData'

/**
 * A schema row's label, with the item's details in a tooltip. A `title` attribute on the row would
 * put warehouse descriptions into autocapture for every click inside the row.
 */
export function SchemaRowLabel({
    item,
    highlight,
    className,
    children,
}: {
    item: TreeDataItem
    highlight?: string
    className?: string
    children: React.ReactNode
}): JSX.Element {
    const tooltip = getSchemaItemTooltip(item)
    const label = (
        <TreeItemLabel highlight={highlight} className={className}>
            {children}
        </TreeItemLabel>
    )
    if (!tooltip) {
        return label
    }
    return (
        <Tooltip>
            <TooltipTrigger render={label} />
            <TooltipContent side="right" className="max-w-xs flex-col items-start">
                <span className="text-xs font-medium">{tooltip.title}</span>
                {tooltip.description ? <span className="text-xs">{tooltip.description}</span> : null}
            </TooltipContent>
        </Tooltip>
    )
}
