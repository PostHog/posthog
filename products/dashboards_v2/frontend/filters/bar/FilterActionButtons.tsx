import './FilterActionButtons.css'

import { Button } from '@posthog/quill'

import type { FilterAction } from '../filterDefinition'

/** A filter's own actions, such as Edit and Remove, as buttons in a control's popover. Each closes the popover first. */
export function FilterActionButtons({
    actions,
    onClose,
}: {
    actions?: FilterAction[]
    onClose: () => void
}): JSX.Element | null {
    if (!actions?.length) {
        return null
    }
    return (
        <>
            {actions.map((action) => (
                <Button
                    key={action.key}
                    size="sm"
                    variant="link-muted"
                    className={action.destructive ? 'FilterActionButtons--destructive' : undefined}
                    data-attr={action.dataAttr}
                    onClick={() => {
                        onClose()
                        action.onSelect()
                    }}
                >
                    {action.label}
                </Button>
            ))}
        </>
    )
}
