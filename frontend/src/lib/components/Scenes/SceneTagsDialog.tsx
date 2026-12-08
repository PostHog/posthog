import { ComponentProps } from 'react'

import {
    Button,
    Dialog,
    DialogBody,
    DialogClose,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
} from '@posthog/quill'

import { SceneTagsCombobox } from './SceneTagsCombobox'

type SceneTagsDialogProps = ComponentProps<typeof SceneTagsCombobox> & {
    open: boolean
    onOpenChange: (open: boolean) => void
    /** What the tags are for on this kind of object, such as which list filters by them. */
    description: string
}

/**
 * Edits tags for `SceneMenuBarTagsItem`. The scene renders it outside the menu bar, because the menu that
 * opens it unmounts when it closes. Tags save as they change, so the dialog has nothing to submit.
 */
export function SceneTagsDialog({ open, onOpenChange, description, ...combobox }: SceneTagsDialogProps): JSX.Element {
    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Edit tags</DialogTitle>
                    <DialogDescription>{description}</DialogDescription>
                </DialogHeader>
                <DialogBody>
                    <SceneTagsCombobox {...combobox} />
                </DialogBody>
                <DialogFooter>
                    <DialogClose render={<Button variant="primary" />}>Done</DialogClose>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
