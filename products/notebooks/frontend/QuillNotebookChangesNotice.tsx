import { IconInfo } from '@posthog/icons'
import {
    Badge,
    Button,
    Callout,
    CalloutActions,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Spinner,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import { NotebookChangesDiffEditor } from './NotebookChangesDiffEditor'

export function QuillNotebookChangesNotice({
    previousMarkdown,
    previousViewedAt,
    markdown,
    showChanges,
    setShowChanges,
    dismissChanges,
}: {
    previousMarkdown: string
    previousViewedAt: string
    markdown: string
    showChanges: boolean
    setShowChanges: (show: boolean) => void
    dismissChanges: () => void
}): JSX.Element {
    return (
        <div data-quill className="mb-4">
            <Callout tone="info">
                <CalloutIcon>
                    <IconInfo />
                </CalloutIcon>
                <CalloutContent>
                    <CalloutDescription>
                        This notebook has changed since your last visit on this browser.
                    </CalloutDescription>
                </CalloutContent>
                <CalloutActions>
                    <Button variant="outline" onClick={() => setShowChanges(true)}>
                        Review changes
                    </Button>
                </CalloutActions>
                <CalloutClose onClick={dismissChanges} />
            </Callout>
            <Credenza open={showChanges} onOpenChange={setShowChanges}>
                <CredenzaContent className="sm:max-w-200">
                    <CredenzaHeader>
                        <CredenzaTitle>Changes since your last visit</CredenzaTitle>
                        <CredenzaDescription>
                            <span>Compared with the version you viewed </span>
                            <TZLabel time={previousViewedAt} />
                            <span> on this browser.</span>
                        </CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody viewportClassName="flex flex-col gap-2">
                        <div className="flex flex-wrap gap-2">
                            <Badge variant="destructive">Removed</Badge>
                            <Badge variant="success">Added</Badge>
                        </div>
                        <div className="break-words font-mono text-sm" data-attr="notebook-visit-diff">
                            <NotebookChangesDiffEditor
                                original={previousMarkdown}
                                modified={markdown}
                                fallback={
                                    <div className="flex justify-center py-4">
                                        <Spinner />
                                    </div>
                                }
                            />
                        </div>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <Button variant="primary" onClick={() => setShowChanges(false)}>
                            Close
                        </Button>
                    </CredenzaFooter>
                </CredenzaContent>
            </Credenza>
        </div>
    )
}
