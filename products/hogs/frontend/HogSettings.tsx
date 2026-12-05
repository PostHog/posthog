import './hogsWorkspace.scss'

import { useState } from 'react'

import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaHeader,
    CredenzaTitle,
    Input,
    toast,
} from '@posthog/quill'

import { hogColors, HogPortrait, portraitSlugs } from './HogPortrait'
import { HOG_NAME_MAX_LENGTH } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { failureMessage, HogSnapshot, submitCommand } from './replica'
import { useHogCommand } from './useHogCommand'

function portraitName(slug: string): string {
    const words = slug.replace(/-/g, ' ')
    return `${words.charAt(0).toUpperCase()}${words.slice(1)} portrait`
}

async function undoArchive(project: number, hog: string): Promise<void> {
    try {
        await submitCommand(project, { id: crypto.randomUUID(), topic: hog, command: { kind: 'UnarchiveTopic' } })
        hogsLogic.findMounted({ project })?.actions.refresh()
    } catch (failure) {
        toast.error({
            title: failureMessage(failure, 'Could not restore the Hog. Restore it from Archived Hogs.'),
        })
    }
}

export function HogSettings({
    snapshot,
    project,
    onClose,
    onLeave,
}: {
    snapshot: HogSnapshot
    project: number
    onClose: () => void
    onLeave: () => void
}): JSX.Element {
    const { topic } = snapshot.state
    const [name, setName] = useState(topic.name)
    const [confirm, setConfirm] = useState(false)
    const { run, busy, error } = useHogCommand(project, topic.id)
    const currentSlug = topic.icon?.hedgehog ?? portraitSlugs[parseInt(topic.id.slice(0, 2), 16) % 16]
    const currentColor = topic.icon?.color ?? hogColors[parseInt(topic.id.slice(2, 6), 16) % 7]
    const changeIcon = (hedgehog: string, color: string): void => {
        void run({ kind: 'SetTopicIcon', icon: { hedgehog, color } })
    }
    const leave = async (kind: string): Promise<void> => {
        if (!(await run({ kind }))) {
            return
        }
        onLeave()
        if (kind === 'ArchiveTopic') {
            toast.success({
                title: 'Hog archived',
                description: topic.name,
                action: { label: 'Undo', onClick: () => void undoArchive(project, topic.id) },
            })
        }
    }
    return (
        <Credenza
            open
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-115">
                <CredenzaHeader className="min-w-0 md:pe-10">
                    <CredenzaTitle className="truncate">{topic.name}</CredenzaTitle>
                </CredenzaHeader>
                <CredenzaBody>
                    <div className="HogsSection" data-quill>
                        {error && (
                            <p role="alert" className="text-danger">
                                {error}
                            </p>
                        )}
                        <form
                            onSubmit={async (e) => {
                                e.preventDefault()
                                if (await run({ kind: 'RenameTopic', name: name.trim() })) {
                                    onClose()
                                }
                            }}
                        >
                            <label>
                                Hog name
                                <Input
                                    value={name}
                                    onChange={(e) => setName(e.target.value)}
                                    maxLength={HOG_NAME_MAX_LENGTH}
                                    required
                                />
                            </label>
                            <div className="HogsActions">
                                <Button type="submit" disabled={busy || !name.trim() || name.trim() === topic.name}>
                                    Rename Hog
                                </Button>
                            </div>
                        </form>
                        <div>
                            <h3>Appearance</h3>
                            <div className="HogsIconPicker">
                                {portraitSlugs.map((slug) => (
                                    <button
                                        type="button"
                                        key={slug}
                                        title={portraitName(slug)}
                                        aria-label={portraitName(slug)}
                                        aria-pressed={slug === currentSlug}
                                        disabled={busy}
                                        onClick={() => changeIcon(slug, currentColor)}
                                    >
                                        <HogPortrait
                                            topic={{ id: topic.id, icon: { hedgehog: slug, color: currentColor } }}
                                            size={38}
                                        />
                                    </button>
                                ))}
                            </div>
                        </div>
                        <div className="HogsActions">
                            <Button
                                disabled={busy}
                                onClick={() => void leave(snapshot.state.archived ? 'UnarchiveTopic' : 'ArchiveTopic')}
                            >
                                {snapshot.state.archived ? 'Restore from archive' : 'Archive Hog'}
                            </Button>
                            <Button
                                variant="destructive-outline"
                                disabled={busy}
                                data-attr="hogs-settings-delete"
                                onClick={() => setConfirm(true)}
                            >
                                Delete Hog…
                            </Button>
                        </div>
                    </div>
                    <AlertDialog open={confirm} onOpenChange={setConfirm}>
                        <AlertDialogContent>
                            <AlertDialogHeader>
                                <AlertDialogTitle className="flex min-w-0">
                                    <span className="truncate">{`Delete ${topic.name}`}</span>
                                    <span>?</span>
                                </AlertDialogTitle>
                                <AlertDialogDescription>
                                    This removes the Hog and all of its work. You cannot undo this.
                                </AlertDialogDescription>
                            </AlertDialogHeader>
                            <AlertDialogFooter>
                                <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                                <AlertDialogClose
                                    render={<Button variant="destructive" disabled={busy} />}
                                    data-attr="hogs-settings-delete-confirm"
                                    onClick={() => void leave('DeleteTopic')}
                                >
                                    Delete Hog
                                </AlertDialogClose>
                            </AlertDialogFooter>
                        </AlertDialogContent>
                    </AlertDialog>
                </CredenzaBody>
            </CredenzaContent>
        </Credenza>
    )
}
