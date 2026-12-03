import { IconPlus, IconX } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { LineInsertMenuButtonProps, getLineInsertMenuButtonLabels } from './lineInsertMenuButtonLabels'

export function QuillLineInsertMenuButton(props: LineInsertMenuButtonProps): JSX.Element {
    const { tooltip, ariaLabel, tabIndex } = getLineInsertMenuButtonLabels(props)
    return (
        <Button
            size="icon-sm"
            className="MarkdownNotebook__line-insert-menu-button"
            tooltip={tooltip}
            onClick={props.onClick}
            aria-label={ariaLabel}
            aria-expanded={props.isInsertMenuOpen}
            tabIndex={tabIndex}
        >
            {props.isToolInsertMenuOpen ? <IconX /> : <IconPlus />}
        </Button>
    )
}
