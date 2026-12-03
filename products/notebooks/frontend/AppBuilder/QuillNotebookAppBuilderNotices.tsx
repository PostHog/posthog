import { useState } from 'react'

import { IconInfo, IconWarning } from '@posthog/icons'
import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Spinner,
} from '@posthog/quill'

/** The builder's error, run progress and AI update notices, as quill callouts. */
export function QuillNotebookAppBuilderNotices({
    error,
    runningLabel,
    agentUpdatePending,
    onLoadSavedDraft,
}: {
    error: string | null
    runningLabel: string | null
    agentUpdatePending: boolean
    onLoadSavedDraft: () => void
}): JSX.Element | null {
    const [confirmOpen, setConfirmOpen] = useState(false)
    if (!error && runningLabel === null && !agentUpdatePending) {
        return null
    }
    return (
        <div className="flex flex-col gap-2">
            {error && (
                <Callout tone="destructive">
                    <CalloutIcon>
                        <IconWarning />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutDescription>{error}</CalloutDescription>
                    </CalloutContent>
                </Callout>
            )}
            {runningLabel !== null && (
                <Callout tone="info" toneLabel={null} aria-live="polite">
                    <CalloutIcon>
                        <Spinner />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutDescription>{runningLabel}</CalloutDescription>
                    </CalloutContent>
                </Callout>
            )}
            {agentUpdatePending && (
                <Callout tone="info">
                    <CalloutIcon>
                        <IconInfo />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutDescription>AI updated this app. Your local changes have been kept.</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button variant="outline" onClick={() => setConfirmOpen(true)}>
                            Load saved draft
                        </Button>
                    </CalloutActions>
                </Callout>
            )}
            <AlertDialog open={confirmOpen} onOpenChange={setConfirmOpen}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>Load the saved app?</AlertDialogTitle>
                        <AlertDialogDescription>
                            This replaces your unsaved layout changes with the saved app.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogClose render={<Button variant="outline" />}>Keep editing</AlertDialogClose>
                        <Button
                            variant="primary"
                            onClick={() => {
                                setConfirmOpen(false)
                                onLoadSavedDraft()
                            }}
                        >
                            Load saved draft
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </div>
    )
}
