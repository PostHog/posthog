import { BindLogic } from 'kea'
import { router } from 'kea-router'

import { IconEllipsis } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuSub,
    DropdownMenuSubContent,
    DropdownMenuSubTrigger,
    DropdownMenuTrigger,
    Heading,
    Text,
} from '@posthog/quill'

import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import { QuillNotebookRunAllButton } from 'scenes/notebooks/Notebook/QuillNotebookRunAllButton'

import type { NotebookAppBuilderChrome } from './notebookAppLogic'

interface QuillNotebookAppBuilderHeaderProps {
    shortId: string
    chrome: NotebookAppBuilderChrome
    canEdit: boolean
    editing: boolean
    emptyApp: boolean
    preview: boolean
    published: boolean
    saving: boolean
    onAskAi: () => void
    onTogglePreview: () => void
    onSave: () => void
    onPublish: () => void
    onAddFromTemplate: () => void
    onCopyAppLink: () => void
    onUndo: () => void
    onRedo: () => void
    onAppSettings: () => void
    onUnpublish: () => void
}

function QuillNotebookAppBuilderMenu({
    chrome,
    canEdit,
    editing,
    emptyApp,
    published,
    onAddFromTemplate,
    onCopyAppLink,
    onUndo,
    onRedo,
    onAppSettings,
    onUnpublish,
}: QuillNotebookAppBuilderHeaderProps): JSX.Element {
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={<Button size="icon" aria-label="More app actions" tooltip="More app actions" />}
            >
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-48">
                <DropdownMenuGroup>
                    <DropdownMenuItem onClick={() => router.actions.push(chrome.notebookUrl)}>
                        Open notebook
                    </DropdownMenuItem>
                    {editing && !emptyApp && (
                        <DropdownMenuItem
                            onClick={onAddFromTemplate}
                            disabledReason={chrome.templateDisabledReason}
                            data-attr="notebook-app-add-from-template"
                        >
                            Add from template…
                        </DropdownMenuItem>
                    )}
                    {published && (
                        <DropdownMenuItem onClick={() => router.actions.push(chrome.appUrl)}>
                            View published app
                        </DropdownMenuItem>
                    )}
                    <DropdownMenuItem onClick={onCopyAppLink} disabledReason={chrome.copyLinkDisabledReason}>
                        Copy app link
                    </DropdownMenuItem>
                </DropdownMenuGroup>
                {canEdit && (
                    <>
                        <DropdownMenuSeparator />
                        <DropdownMenuGroup>
                            <DropdownMenuSub>
                                <DropdownMenuSubTrigger>Edit history</DropdownMenuSubTrigger>
                                <DropdownMenuSubContent>
                                    <DropdownMenuItem onClick={onUndo} disabledReason={chrome.undoDisabledReason}>
                                        Undo
                                    </DropdownMenuItem>
                                    <DropdownMenuItem onClick={onRedo} disabledReason={chrome.redoDisabledReason}>
                                        Redo
                                    </DropdownMenuItem>
                                </DropdownMenuSubContent>
                            </DropdownMenuSub>
                            <DropdownMenuItem onClick={onAppSettings}>App settings</DropdownMenuItem>
                        </DropdownMenuGroup>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem
                            variant="destructive"
                            onClick={onUnpublish}
                            disabledReason={chrome.unpublishDisabledReason}
                        >
                            Unpublish
                        </DropdownMenuItem>
                    </>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}

export function QuillNotebookAppBuilderHeader(props: QuillNotebookAppBuilderHeaderProps): JSX.Element {
    const { shortId, chrome, canEdit, preview, saving, onAskAi, onTogglePreview, onSave, onPublish } = props
    return (
        <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
                <Heading size="lg" render={<h2 className="m-0" />}>
                    App builder
                </Heading>
                <Text size="xs" variant="muted">
                    {chrome.status}
                </Text>
            </div>
            <div className="flex flex-wrap items-center gap-2">
                {canEdit && (
                    <>
                        <Button
                            variant="outline"
                            disabledReason={chrome.askAiDisabledReason}
                            onClick={onAskAi}
                            data-attr="notebook-app-ask-ai"
                        >
                            Ask AI
                        </Button>
                        <Button
                            variant="outline"
                            disabledReason={chrome.previewDisabledReason}
                            onClick={onTogglePreview}
                            data-attr="notebook-app-preview"
                        >
                            {chrome.previewLabel}
                        </Button>
                        {preview && (
                            <BindLogic logic={notebookLogic} props={{ shortId }}>
                                <QuillNotebookRunAllButton />
                            </BindLogic>
                        )}
                        <Button
                            variant="outline"
                            loading={saving}
                            onClick={onSave}
                            disabledReason={chrome.saveDisabledReason}
                            data-attr="notebook-app-save"
                        >
                            Save draft
                        </Button>
                        <Button
                            variant="primary"
                            loading={saving}
                            onClick={onPublish}
                            disabledReason={chrome.publishDisabledReason}
                            data-attr="notebook-app-publish"
                        >
                            {chrome.publishLabel}
                        </Button>
                    </>
                )}
                <QuillNotebookAppBuilderMenu {...props} />
            </div>
        </div>
    )
}
