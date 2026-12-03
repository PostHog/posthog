import { ReactNode } from 'react'

import { IconInfo } from '@posthog/icons'
import { Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

/** The notice above a notebook while it prepares a PDF or PNG export. The class names hide it from the export itself. */
export function QuillNotebookExportCallout({
    className,
    description,
    actions,
}: {
    className: string
    description: ReactNode
    actions: ReactNode
}): JSX.Element {
    return (
        <div data-quill className={`${className} mb-4`}>
            <Callout tone="info">
                <CalloutIcon>
                    <IconInfo />
                </CalloutIcon>
                <CalloutContent>
                    <CalloutDescription className="flex flex-col gap-1">{description}</CalloutDescription>
                </CalloutContent>
                <CalloutActions>{actions}</CalloutActions>
            </Callout>
        </div>
    )
}
