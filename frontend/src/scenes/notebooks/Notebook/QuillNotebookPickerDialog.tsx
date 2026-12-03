import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
} from '@posthog/quill'

type QuillNotebookPickerDialogProps = {
    isOpen: boolean
    title: string
    onClose: () => void
    /** Frozen per picker, so the close clicks stay comparable with the LemonUI picker's. */
    closeDataAttr: string
    children: React.ReactNode
}

/** The dialog chrome shared by the notebook's entity pickers. The list inside belongs to each picker. */
export function QuillNotebookPickerDialog({
    isOpen,
    title,
    onClose,
    closeDataAttr,
    children,
}: QuillNotebookPickerDialogProps): JSX.Element {
    return (
        <Credenza
            open={isOpen}
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-200">
                <CredenzaHeader>
                    <CredenzaTitle>{title}</CredenzaTitle>
                </CredenzaHeader>
                <CredenzaBody viewportClassName="flex flex-col gap-3">{children}</CredenzaBody>
                <CredenzaFooter>
                    <Button variant="outline" data-attr={closeDataAttr} onClick={onClose}>
                        Close
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
