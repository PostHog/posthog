import { KeyboardEvent, ReactNode } from 'react'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldLabel,
    Text,
    Textarea,
} from '@posthog/quill'

import type { NotebookMermaidEditorProps } from './NotebookMermaidBlock'

export function QuillNotebookMermaidEditor({
    nodeId,
    isOpen,
    draft,
    saveDisabledReason,
    preview,
    onDraftChange,
    onClose,
    onSave,
}: NotebookMermaidEditorProps & { preview: ReactNode }): JSX.Element {
    const definitionId = `mermaid-definition-${nodeId}`
    const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
        // The notebook editor listens for keys higher up, and the dialog's keys must not reach it.
        event.stopPropagation()
        if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
            event.preventDefault()
            onSave()
        }
    }

    return (
        <Credenza
            open={isOpen}
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
            disablePointerDismissal={!saveDisabledReason}
        >
            <CredenzaContent className="sm:max-w-240" data-attr="notebook-mermaid-editor">
                <CredenzaHeader>
                    <CredenzaTitle>Edit Mermaid diagram</CredenzaTitle>
                    <CredenzaDescription>
                        Update the Mermaid definition and check the preview before saving.
                    </CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody viewportClassName="@container">
                    <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2">
                        <Field className="min-w-0">
                            <FieldLabel htmlFor={definitionId}>Definition</FieldLabel>
                            <Textarea
                                id={definitionId}
                                value={draft}
                                aria-label="Mermaid definition"
                                data-attr="notebook-mermaid-definition"
                                className="max-h-96 font-mono"
                                rows={16}
                                autoFocus
                                onChange={(event) => onDraftChange(event.target.value)}
                                onKeyDown={handleKeyDown}
                            />
                        </Field>
                        <div className="flex min-w-0 flex-col gap-2">
                            <Text size="xs" weight="medium" render={<span />}>
                                Preview
                            </Text>
                            <div className="max-h-96 min-h-72 overflow-auto rounded-md border border-border bg-background p-3">
                                {preview}
                            </div>
                        </div>
                    </div>
                </CredenzaBody>
                <CredenzaFooter>
                    <Button variant="outline" data-attr="notebook-mermaid-editor-cancel" onClick={onClose}>
                        Cancel
                    </Button>
                    <Button
                        variant="primary"
                        data-attr="notebook-mermaid-editor-save"
                        disabledReason={saveDisabledReason}
                        onClick={onSave}
                    >
                        Save diagram
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
