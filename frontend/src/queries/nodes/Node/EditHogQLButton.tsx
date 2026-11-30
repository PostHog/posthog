import { Button } from '@posthog/quill'

import { IconQueryEditor } from 'lib/lemon-ui/icons'
import { LemonButton, LemonButtonWithoutSideActionProps } from 'lib/lemon-ui/LemonButton'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { urls } from 'scenes/urls'

export interface EditHogQLButtonProps extends LemonButtonWithoutSideActionProps {
    hogql: string
}

export function EditHogQLButton({ hogql, ...props }: EditHogQLButtonProps): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <Button
                variant="outline"
                size="icon"
                nativeButton={false}
                render={<LinkPrimitive to={urls.sqlEditor({ query: hogql })} />}
                tooltip="Edit SQL directly"
                aria-label="Edit SQL directly"
                data-attr={props['data-attr'] ?? 'open-json-editor-button'}
            >
                <IconQueryEditor />
            </Button>
        )
    }

    return (
        <LemonButton
            data-attr="open-json-editor-button"
            type="secondary"
            to={urls.sqlEditor({ query: hogql })}
            icon={<IconQueryEditor />}
            tooltip="Edit SQL directly"
            {...props}
        />
    )
}
