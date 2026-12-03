import { IconX } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { LineInsertMenuButtonProps, getLineInsertMenuButtonLabels } from './lineInsertMenuButtonLabels'
import { QuillLineInsertMenuButton } from './QuillLineInsertMenuButton'

export function LineInsertMenuButton(props: LineInsertMenuButtonProps): JSX.Element {
    const quillSurface = useQuillSurface()
    if (quillSurface) {
        return <QuillLineInsertMenuButton {...props} />
    }
    const { tooltip, ariaLabel, tabIndex } = getLineInsertMenuButtonLabels(props)
    return (
        <LemonButton
            size="xsmall"
            icon={
                <span className="MarkdownNotebook__line-insert-menu-icon">
                    {props.isToolInsertMenuOpen ? <IconX /> : '+'}
                </span>
            }
            className="MarkdownNotebook__line-insert-menu-button"
            active={props.isToolInsertMenuOpen}
            tooltip={tooltip}
            onClick={props.onClick}
            aria-label={ariaLabel}
            aria-expanded={props.isInsertMenuOpen}
            tabIndex={tabIndex}
        />
    )
}
