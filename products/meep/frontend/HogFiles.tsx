import './hogResources.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useCallback, useEffect, useRef, useState } from 'react'

import {
    IconFolder,
    IconDocument,
    IconDownload,
    IconSidePanel,
    IconCopy,
    IconChevronDown,
    IconChevronRight,
    IconEllipsis,
} from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuTrigger, DropdownMenuContent, DropdownMenuItem } from '@posthog/quill'

import api from 'lib/api'
import { downloadBlob } from 'lib/components/ExportButton/exporter'
import { Link } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

import { hogFileContentUrl, hogFileRevision } from './hogFileData'
import { HogFileImage } from './HogFileImage'
import { HogFileMedia, hogMediaType } from './HogFileMedia'
import { HogFilePreview } from './HogFilePreview'
import { HogLoading } from './HogLoading'
import { hogUrl } from './hogSections'
import { meepLogic } from './meepLogic'
import { useHogCommand } from './useHogCommand'
import { HogFileEntry, useHogFiles } from './useHogFiles'
import { useMeepResource } from './useMeepResource'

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
    const { hogs } = useValues(meepLogic({ project }))
    const state = hogs?.[hog]?.state as
        | {
              archived_threads?: string[]
              threads: { id: string; key?: string; subject?: string; state: unknown }[]
              tasks?: { id: string; files?: string[] }[]
          }
        | undefined
    const reviews = (state?.threads ?? []).flatMap((thread) => {
        if (
            !thread.key?.startsWith('file-review/') ||
            state?.archived_threads?.includes(thread.id) ||
            !thread.state ||
            typeof thread.state !== 'object' ||
            !('NeedsYou' in thread.state)
        ) {
            return []
        }
        const review = thread.state.NeedsYou as {
            suggestions?: ({ ChooseFileRevision?: { path: string; current: number; candidate: number } } | string)[]
        }
        const revision = review.suggestions?.flatMap((suggestion) =>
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
    const { run, busy, error } = useHogCommand(project, hog)
    const [confirming, setConfirming] = useState<string>()
    const [localItem, setLocalItem] = useState<string | null>(null)
    const choose = onItem ?? setLocalItem
    const list = useHogFiles(project, hog)
    const activePath = onItem ? item : localItem
    const selected = list.value?.find((entry) => entry.path === activePath)
    const task =
        selected?.artifact?.task ?? state?.tasks?.find((task) => selected && task.files?.includes(selected.path))?.id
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
    }, [folder, list.value, activePath])
    const [hideTree, setHideTree] = useState(false)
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
    const preview = useMeepResource(
        useCallback(
            async (signal: AbortSignal) => {
                if (!selectedUrl) {
                    return null
                }
                const response = await api.getResponse(selectedUrl, { signal })
                if (!response.ok) {
                    throw new Error(`Could not open this file (${response.status}).`)
                }
                const blob = await response.blob()
                const media = hogMediaType(activePath ?? '', blob.type)
                const text = !media && blob.size <= 5 * 1024 * 1024 ? await blob.text() : null
                return {
                    blob,
                    media,
                    text: text?.includes('\0') ? null : text,
                    revision: response.headers.get('x-meep-revision'),
                }
            },
            [activePath, selectedUrl]
        )
    )
    const tree = (entries: HogFileEntry[], prefix = ''): JSX.Element => {
        const folders = new Map<string, HogFileEntry[]>()
        const leaves: HogFileEntry[] = []
        for (const entry of entries) {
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
            <div className="MeepFiles__branch">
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
                            <IconChevronRight className="MeepFiles__chevron" />
                            <IconFolder />
                            <span title={name}>{prefix ? name : name.charAt(0).toUpperCase() + name.slice(1)}</span>
                            <small>{children.length}</small>
                            <button
                                type="button"
                                className="MeepFiles__copy"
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
                    <div className="MeepFiles__leaf" key={entry.path} data-selected={selected === entry}>
                        <button type="button" className="MeepFiles__select" onClick={() => choose(entry.path)}>
                            <IconDocument />
                            <span title={entry.path}>{entry.path.slice(prefix.length)}</span>
                        </button>
                        <button
                            type="button"
                            className="MeepFiles__copy"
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
    if (list.error) {
        return (
            <p role="alert">
                {list.error} <Button onClick={list.retry}>Retry</Button>
            </p>
        )
    }
    if (!list.value) {
        return <HogLoading label="Loading files…" />
    }
    const warning = list.warning && (
        <p role="alert">
            {list.warning} <Button onClick={list.retry}>Retry</Button>
        </p>
    )
    if (!list.value.length && !list.warning) {
        return (
            <div>
                {reviewLinks}
                <div className="MeepFiles__empty">
                    <IconDocument />
                    <strong>Nothing written yet</strong>
                    <p className="mb-0 text-muted">
                        Notes, reports and tables this Hog and its tasks write are kept here. Ask it for one in chat.
                    </p>
                </div>
            </div>
        )
    }
    const controls = selected && (
        <div className="MeepFiles__tools">
            <Button
                size="icon-sm"
                title="Download"
                aria-label="Download"
                disabled={!preview.value}
                onClick={() => {
                    if (preview.value) {
                        downloadBlob(preview.value.blob, selected.path.split('/').at(-1) || 'file')
                    }
                }}
            >
                <IconDownload />
            </Button>
            {(task || !selected.artifact) && (
                <DropdownMenu>
                    <DropdownMenuTrigger render={<Button size="sm" aria-label="File actions" />}>
                        <span className="MeepFiles__label">
                            File actions <IconChevronDown />
                        </span>
                        <IconEllipsis className="MeepFiles__compact" />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        {task && (
                            <DropdownMenuItem onClick={() => router.actions.push(hogUrl(hog, 'tasks', task))}>
                                Open task
                            </DropdownMenuItem>
                        )}
                        {preview.value?.revision && (
                            <DropdownMenuItem onClick={() => copyLink(selected.path, preview.value?.revision)}>
                                Copy revision link
                            </DropdownMenuItem>
                        )}
                        {!selected.artifact && (
                            <DropdownMenuItem onClick={() => setConfirming(selected.path)}>
                                Delete file
                            </DropdownMenuItem>
                        )}
                    </DropdownMenuContent>
                </DropdownMenu>
            )}
        </div>
    )
    return (
        <div className="MeepFiles">
            {reviewLinks}
            {warning}
            <div className="MeepFiles__layout">
                {(!selected || !hideTree) && (
                    <nav className="MeepFiles__tree" aria-label="File tree">
                        {selected && (
                            <div className="MeepFiles__treeHead MeepFiles__toggle">
                                <span>Files</span>
                                <Button
                                    size="icon-sm"
                                    title="Hide file tree"
                                    aria-label="Hide file tree"
                                    onClick={() => setHideTree(true)}
                                >
                                    <IconSidePanel />
                                </Button>
                            </div>
                        )}
                        {tree(list.value)}
                    </nav>
                )}
                {selected && (
                    <section className="MeepFiles__preview">
                        <header className="MeepFiles__previewHead">
                            {hideTree && (
                                <span className="MeepFiles__toggle">
                                    <Button
                                        size="icon-sm"
                                        autoFocus
                                        title="Show file tree"
                                        aria-label="Show file tree"
                                        onClick={() => setHideTree(false)}
                                    >
                                        <IconSidePanel />
                                    </Button>
                                </span>
                            )}
                            <span className="MeepFiles__previewName">
                                <strong>{selected.path.split('/').at(-1)}</strong>
                                <small>
                                    {[
                                        selected.path.split('/').slice(0, -1).join(' / '),
                                        revision && `Revision ${revision}`,
                                    ]
                                        .filter(Boolean)
                                        .join(' · ')}
                                </small>
                            </span>
                            {controls}
                        </header>
                        <div className="MeepFiles__previewBody">
                            {preview.error ? (
                                <p role="alert">
                                    {preview.error} <Button onClick={preview.retry}>Retry</Button>
                                </p>
                            ) : !preview.value ? (
                                <HogLoading label="Loading file…" />
                            ) : preview.value.media ? (
                                <HogFileMedia
                                    key={selectedUrl}
                                    blob={preview.value.blob}
                                    path={selected.path}
                                    type={preview.value.media}
                                />
                            ) : /\.(png|jpe?g|gif|webp|avif|bmp|ico)$/i.test(selected.path) ? (
                                <HogFileImage blob={preview.value.blob} path={selected.path} />
                            ) : preview.value.text === null ? (
                                <div className="MeepFiles__empty">
                                    <IconDocument />
                                    <p>There is no preview for this file type.</p>
                                    <Button
                                        size="sm"
                                        variant="outline"
                                        onClick={() =>
                                            downloadBlob(preview.value!.blob, selected.path.split('/').at(-1) || 'file')
                                        }
                                    >
                                        <IconDownload />
                                        Download
                                    </Button>
                                </div>
                            ) : (
                                <HogFilePreview key={selected.url} path={selected.path} text={preview.value.text} />
                            )}
                            {!selected.artifact && confirming === selected.path && (
                                <div className="flex items-center gap-2">
                                    <span>Delete this file?</span>
                                    <Button
                                        disabled={busy}
                                        onClick={async () => {
                                            if (await run({ kind: 'DeleteFile', path: selected.path })) {
                                                choose(null)
                                                setConfirming(undefined)
                                                list.retry()
                                            }
                                        }}
                                    >
                                        Delete
                                    </Button>
                                    <Button onClick={() => setConfirming(undefined)}>Cancel</Button>
                                </div>
                            )}
                            {error && <p role="alert">{error}</p>}
                        </div>
                    </section>
                )}
            </div>
        </div>
    )
}
