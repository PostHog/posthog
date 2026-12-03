import { useActions } from 'kea'

import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutTitle } from '@posthog/quill'

import { notebookLogic } from './notebookLogic'

export function QuillNotebookHistoryWarning(): JSX.Element {
    const { clearPreviewContent, revertToPreviewContent, duplicateNotebook } = useActions(notebookLogic)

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
                <Button variant="outline" onClick={() => clearPreviewContent()}>
                    Cancel
                </Button>
                <Button variant="outline" onClick={() => duplicateNotebook()}>
                    Create a copy
                </Button>
                <Button variant="primary" onClick={() => revertToPreviewContent()}>
                    Revert to this version
                </Button>
            </CalloutActions>
        </Callout>
    )
}
