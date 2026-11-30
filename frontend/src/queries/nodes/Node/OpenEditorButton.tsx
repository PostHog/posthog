import { Button } from '@posthog/quill'

import { IconPreview } from 'lib/lemon-ui/icons'
import { LemonButton, LemonButtonWithoutSideActionProps } from 'lib/lemon-ui/LemonButton'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { urls } from 'scenes/urls'

import { Node } from '~/queries/schema/schema-general'

export interface OpenEditorButtonProps extends LemonButtonWithoutSideActionProps {
    query: Node | null
}

export function OpenEditorButton({ query, ...props }: OpenEditorButtonProps): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface && query) {
        return (
            <Button
                variant="outline"
                size="icon"
                nativeButton={false}
                render={<LinkPrimitive to={urls.insightNew({ query })} />}
                tooltip="Open as a new insight"
                aria-label="Open as a new insight"
                data-attr={props['data-attr'] ?? 'open-json-editor-button'}
            >
                <IconPreview />
            </Button>
        )
    }

    return (
        <LemonButton
            data-attr="open-json-editor-button"
            type="secondary"
            to={query ? urls.insightNew({ query }) : undefined}
            icon={<IconPreview />}
            tooltip="Open as a new insight"
            size="small"
            {...props}
        />
    )
}
