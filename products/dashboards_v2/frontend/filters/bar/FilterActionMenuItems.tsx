import { DropdownMenuGroup, DropdownMenuItem, DropdownMenuSeparator } from '@posthog/quill'

import type { MenuParts } from '../../menu/MenuActionList'
import type { FilterAction } from '../filterDefinition'

const DROPDOWN: Pick<MenuParts, 'Group' | 'Separator' | 'Item'> = {
    Group: DropdownMenuGroup,
    Separator: DropdownMenuSeparator,
    Item: DropdownMenuItem,
}

/** A filter's own actions, such as Edit and Remove, at the bottom of a control's dropdown or alone in a right-click menu. */
export function FilterActionMenuItems({
    actions,
    parts = DROPDOWN,
    separated = true,
}: {
    actions?: FilterAction[]
    parts?: Pick<MenuParts, 'Group' | 'Separator' | 'Item'>
    separated?: boolean
}): JSX.Element | null {
    if (!actions?.length) {
        return null
    }
    const { Group, Separator, Item } = parts
    return (
        <>
            {separated && <Separator />}
            <Group>
                {actions.map((action) => (
                    <Item
                        key={action.key}
                        variant={action.destructive ? 'destructive' : 'default'}
                        data-attr={action.dataAttr}
                        onClick={action.onSelect}
                    >
                        {action.label}
                    </Item>
                ))}
            </Group>
        </>
    )
}
