import './hogResources.scss'
import './hogWork.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronRight, IconCopy, IconDocument, IconFolder, IconSidePanel, IconUpload } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

import { uploadChatFile } from './chatFiles'
import { hogFileContentUrl, hogFileRevision } from './hogFileData'
import { type HogFileEntry, hogFilesLogic } from './hogFilesLogic'
import { HogFileTreeSkeleton } from './HogFileTreeSkeleton'
import { HogFileView } from './HogFileView'
import { HogFloat } from './HogFloat'
import { hogLogic } from './hogLogic'
import { HogNotFound } from './HogNotFound'
import { HogSectionComposer } from './HogSectionComposer'
import { hogUrl } from './hogSections'
import { failureMessage } from './replica'
import { useHogHeaderActions } from './useHogHeaderActions'

export function HogFiles({
    project,
    hog,
    item,
    onItem,
}: {
    project: number
    hog: string
    item?: string
    onItem?: (id: string | null) => void
}): JSX.Element {
    const { state } = useValues(hogLogic({ project, hog }))
    const reviews = (state?.threads ?? []).flatMap((thread) => {
        const review = typeof thread.state === 'object' ? thread.state.NeedsYou : undefined
        const fileReview = thread.key.startsWith('file-review/') && !state?.archived_threads.includes(thread.id)
        if (!review || !fileReview) {
            return []
        }
        const revision = review.suggestions.flatMap((suggestion) =>
            typeof suggestion === 'object' && suggestion.ChooseFileRevision ? [suggestion.ChooseFileRevision] : []
        )[0]
        return [{ thread, revision }]
    })
    const reviewLinks = reviews.map(({ thread, revision }) => (
        <div key={thread.id} className="mb-3 flex flex-wrap items-center gap-3">
            <Link to={hogUrl(hog, 'needs', thread.id)}>Review {thread.subject || 'file revision'}</Link>
            {revision && (
                <>
                    <Link to={hogUrl(hog, 'files', revision.path) + '&revision=' + revision.current}>
                        Current revision {revision.current}
                    </Link>
                    <Link to={hogUrl(hog, 'files', revision.path) + '&revision=' + revision.candidate}>
                        Competing revision {revision.candidate}
                    </Link>
                </>
            )}
        </div>
    ))
    const [localItem, setLocalItem] = useState<string | null>(null)
    const choose = onItem ?? setLocalItem
    const filesLogic = hogFilesLogic({ project, hog })
    const { entries, warning: listWarning, error: listError } = useValues(filesLogic)
    const { requestHogFiles, retryHogFiles } = useActions(filesLogic)
    useEffect(() => {
        requestHogFiles()
    }, [requestHogFiles])
    const activePath = onItem ? item : localItem
    const selected = entries?.find((entry) => entry.path === activePath)
    const { location } = useValues(router)
    const params = new URLSearchParams(location.search)
    const revision = selected && !selected.artifact ? hogFileRevision(params.get('revision')) : null
    const selectedUrl = selected && hogFileContentUrl(selected, revision)
    const legacyFolder = activePath?.endsWith('/') ? activePath.slice(0, -1) : null
    const folder = legacyFolder ?? params.get('folder')
    const folderRow = useRef<HTMLElement | null>(null)
    useEffect(() => {
        if (legacyFolder && onItem) {
            router.actions.replace(hogUrl(hog, 'files') + '&folder=' + encodeURIComponent(legacyFolder))
        }
    }, [hog, legacyFolder, onItem])
    useEffect(() => {
        if (folder && folderRow.current) {
            let ancestor = folderRow.current.closest('details')
            while (ancestor) {
                ancestor.open = true
                ancestor = ancestor.parentElement?.closest('details') ?? null
            }
            folderRow.current.scrollIntoView({ block: 'nearest' })
        }
    }, [folder, entries, activePath])
    const [hideTree, setHideTree] = useState(false)
    const uploadPicker = useRef<HTMLInputElement>(null)
    const [uploading, setUploading] = useState(false)
    const [uploadError, setUploadError] = useState('')
    const header = useHogHeaderActions()
    async function upload(picked: File[]): Promise<void> {
        setUploading(true)
        setUploadError('')
        try {
            for (const file of picked) {
                await uploadChatFile(project, hog, file)
            }
            retryHogFiles()
        } catch (failure) {
            setUploadError(failureMessage(failure, 'Could not upload the file. Try again.'))
        } finally {
            setUploading(false)
        }
    }
    function copyLink(path: string, revision?: string | null): void {
        const isFolder = path.endsWith('/')
        const target = new URL(
            '/project/' + project + hogUrl(hog, 'files', isFolder ? null : path),
            window.location.origin
        )
        if (isFolder) {
            target.searchParams.set('folder', path.slice(0, -1))
        }
        if (revision) {
            target.searchParams.set('revision', revision)
        }
        void copyToClipboard(target.toString(), isFolder ? 'folder link' : 'file link')
    }
    const tree = (branch: HogFileEntry[], prefix = ''): JSX.Element => {
        const folders = new Map<string, HogFileEntry[]>()
        const leaves: HogFileEntry[] = []
        for (const entry of branch) {
            const tail = entry.path.slice(prefix.length)
            const slash = tail.indexOf('/')
            if (slash < 0) {
                leaves.push(entry)
                continue
            }
            const folder = tail.slice(0, slash)
            const children = folders.get(folder)
            if (children) {
                children.push(entry)
            } else {
                folders.set(folder, [entry])
            }
        }
        return (
            <div className="HogsFiles__branch">
                {[...folders].map(([name, children]) => (
                    <details
                        key={name}
                        open={
                            !prefix ||
                            activePath?.startsWith(prefix + name + '/') ||
                            (folder != null && (folder + '/').startsWith(prefix + name + '/')) ||
                            undefined
                        }
                    >
                        <summary
                            ref={folder === prefix + name ? folderRow : undefined}
                            aria-current={folder === prefix + name ? 'location' : undefined}
                        >
                            <IconChevronRight className="HogsFiles__chevron" />
                            <IconFolder />
                            <span title={name}>{prefix ? name : name.charAt(0).toUpperCase() + name.slice(1)}</span>
                            <small>{children.length}</small>
                            <button
                                type="button"
                                className="HogsFiles__copy"
                                aria-label={'Copy folder link for ' + name}
                                onClick={(event) => {
                                    event.preventDefault()
                                    copyLink(prefix + name + '/')
                                }}
                            >
                                <IconCopy />
                            </button>
                        </summary>
                        {tree(children, prefix + name + '/')}
                    </details>
                ))}
                {leaves.map((entry) => (
                    <div className="HogsFiles__leaf" key={entry.path} data-selected={selected === entry}>
                        <button type="button" className="HogsFiles__select" onClick={() => choose(entry.path)}>
                            <IconDocument />
                            <span title={entry.path}>{entry.path.slice(prefix.length)}</span>
                        </button>
                        <button
                            type="button"
                            className="HogsFiles__copy"
                            aria-label={'Copy file link for ' + entry.path}
                            onClick={() => copyLink(entry.path)}
                        >
                            <IconCopy />
                        </button>
                    </div>
                ))}
            </div>
        )
    }
    if (listError) {
        return (
            <p role="alert">
                {listError} <Button onClick={retryHogFiles}>Retry</Button>
            </p>
        )
    }
    if (!entries) {
        return <HogFileTreeSkeleton />
    }
    const warning = listWarning && (
        <p role="alert">
            {listWarning} <Button onClick={retryHogFiles}>Retry</Button>
        </p>
    )
    const picker = (
        <input
            type="file"
            multiple
            hidden
            ref={uploadPicker}
            onChange={(event) => {
                const picked = Array.from(event.target.files ?? [])
                event.target.value = ''
                void upload(picked)
            }}
        />
    )
    if (!entries.length && !listWarning) {
        return (
            <div>
                {reviewLinks}
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>Nothing written yet</h3>
                    <p>Files this Hog writes and files you upload are kept here.</p>
                    {picker}
                    <Button variant="outline" disabled={uploading} onClick={() => uploadPicker.current?.click()}>
                        <IconUpload />
                        {uploading ? 'Uploading…' : 'Upload file'}
                    </Button>
                    {uploadError && <p role="alert">{uploadError}</p>}
                </div>
            </div>
        )
    }
    const missingItem = !!onItem && !!activePath && !legacyFolder && !selected && !listWarning
    if (missingItem) {
        return (
            <HogNotFound
                title="File not found"
                description="It may have been deleted, or the link is out of date."
                action="Back to files"
                onAction={() => choose(null)}
            />
        )
    }
    const showTree = !selected || !hideTree
    const uploadAction = (
        <Button variant="outline" disabled={uploading} onClick={() => uploadPicker.current?.click()}>
            <IconUpload />
            {uploading ? 'Uploading…' : 'Upload file'}
        </Button>
    )
    return (
        <div className="HogsFiles">
            {picker}
            {header ? createPortal(uploadAction, header) : uploadAction}
            {reviewLinks}
            {warning}
            {uploadError && !showTree && <p role="alert">{uploadError}</p>}
            <div className="HogsFiles__layout">
                {showTree && (
                    <nav className="HogsFiles__tree" aria-label="File tree">
                        {selected && (
                            <div className="HogsFiles__treeHead HogsFiles__toggle">
                                <Button
                                    size="icon-sm"
                                    tooltip="Hide file tree"
                                    aria-label="Hide file tree"
                                    onClick={() => setHideTree(true)}
                                >
                                    <IconSidePanel />
                                </Button>
                            </div>
                        )}
                        {uploadError && <p role="alert">{uploadError}</p>}
                        {tree(entries)}
                    </nav>
                )}
                {selected && selectedUrl && (
                    <HogFileView
                        project={project}
                        hog={hog}
                        selected={selected}
                        url={selectedUrl}
                        revision={revision}
                        task={selected.artifact?.task}
                        hideTree={hideTree}
                        onShowTree={() => setHideTree(false)}
                        onCopyLink={copyLink}
                        onDeleted={() => {
                            choose(null)
                            retryHogFiles()
                        }}
                        footer={
                            onItem && (
                                <HogSectionComposer project={project} hog={hog} section="files" item={selected.path} />
                            )
                        }
                    />
                )}
            </div>
        </div>
    )
}
