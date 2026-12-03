import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutTitle } from '@posthog/quill'

import { useNotebookHistoryWarningActions } from './notebookHistoryEntries'

export function QuillNotebookHistoryWarning(): JSX.Element {
    const { cancel, revert, copy } = useNotebookHistoryWarningActions()

    return (
        <Callout tone="info" className="mb-6">
            <CalloutContent>
                <CalloutTitle>Hello time traveller!</CalloutTitle>
                <CalloutDescription>
                    You are viewing an older revision of this Notebook. You can choose to revert to this version, or
                    create a copy of it.
                </CalloutDescription>
            </CalloutContent>
            <CalloutActions className="flex-wrap">
                <Button variant="outline" onClick={cancel}>
                    Cancel
                </Button>
                <Button variant="outline" onClick={copy}>
                    Create a copy
                </Button>
                <Button variant="primary" onClick={revert}>
                    Revert to this version
                </Button>
            </CalloutActions>
        </Callout>
    )
}
