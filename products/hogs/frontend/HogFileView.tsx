import './hogResources.scss'

import { useActions, useAsyncActions, useValues } from 'kea'
import { router } from 'kea-router'
import { type ReactNode, useState } from 'react'

import { IconChevronDown, IconDocument, IconDownload, IconEllipsis, IconSidePanel } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@posthog/quill'

import { downloadBlob } from 'lib/components/ExportButton/exporter'

import { hogCommandLogic } from './hogCommandLogic'
import { hogFileContentLogic } from './hogFileContentLogic'
import { HogFileImage } from './HogFileImage'
import { HogFileMedia } from './HogFileMedia'
import { HogFilePreview } from './HogFilePreview'
import type { HogFileEntry } from './hogFilesLogic'
import { HogFileTreeSkeleton } from './HogFileTreeSkeleton'
import { hogUrl } from './hogSections'

export function HogFileView({
    project,
    hog,
    selected,
    url,
    revision,
    task,
    hideTree,
    onShowTree,
    onCopyLink,
    onDeleted,
    footer,
}: {
    project: number
    hog: string
    selected: HogFileEntry
    url: string
    revision: string | null
    task?: string
    hideTree: boolean
    onShowTree: () => void
    onCopyLink: (path: string, revision?: string | null) => void
    onDeleted: () => void
    footer?: ReactNode
}): JSX.Element {
    const contentLogic = hogFileContentLogic({ url, path: selected.path })
    const { content, contentError } = useValues(contentLogic)
    const { loadHogFileContent } = useActions(contentLogic)
    const commandLogic = hogCommandLogic({ project, hog, intent: 'files' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [confirming, setConfirming] = useState<string>()
    const fileName = selected.path.split('/').at(-1) || 'file'
    const showActions = !!task || !selected.artifact
    const confirmingDelete = !selected.artifact && confirming === selected.path
    return (
        <section className="HogsFiles__preview">
            <header className="HogsFiles__previewHead">
                {hideTree && (
                    <span className="HogsFiles__toggle">
                        <Button
                            size="icon-sm"
                            autoFocus
                            tooltip="Show file tree"
                            aria-label="Show file tree"
                            onClick={onShowTree}
                        >
                            <IconSidePanel />
                        </Button>
                    </span>
                )}
                <span className="HogsFiles__previewName">
                    <strong>{selected.path.split('/').at(-1)}</strong>
                    <small>
                        {[selected.path.split('/').slice(0, -1).join(' / '), revision && `Revision ${revision}`]
                            .filter(Boolean)
                            .join(' · ')}
                    </small>
                </span>
                <div className="HogsFiles__tools">
                    <Button
                        size="icon-sm"
                        tooltip="Download"
                        aria-label="Download"
                        disabled={!content}
                        onClick={() => {
                            if (content) {
                                downloadBlob(content.blob, fileName)
                            }
                        }}
                    >
                        <IconDownload />
                    </Button>
                    {showActions && (
                        <DropdownMenu>
                            <DropdownMenuTrigger render={<Button size="sm" aria-label="File actions" />}>
                                <span className="HogsFiles__label">
                                    File actions <IconChevronDown />
                                </span>
                                <IconEllipsis className="HogsFiles__compact" />
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                                {task && (
                                    <DropdownMenuItem onClick={() => router.actions.push(hogUrl(hog, 'tasks', task))}>
                                        Open task
                                    </DropdownMenuItem>
                                )}
                                {content?.revision && (
                                    <DropdownMenuItem onClick={() => onCopyLink(selected.path, content.revision)}>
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
            </header>
            <div className="HogsFiles__previewBody">
                {contentError ? (
                    <p role="alert">
                        {contentError} <Button onClick={() => loadHogFileContent()}>Retry</Button>
                    </p>
                ) : !content ? (
                    <HogFileTreeSkeleton label="Loading file" />
                ) : content.media ? (
                    <HogFileMedia key={url} blob={content.blob} path={selected.path} type={content.media} />
                ) : /\.(png|jpe?g|gif|webp|avif|bmp|ico)$/i.test(selected.path) ? (
                    <HogFileImage blob={content.blob} path={selected.path} />
                ) : content.text === null ? (
                    <div className="HogsFiles__empty">
                        <IconDocument />
                        <p>There is no preview for this file type.</p>
                        <Button size="sm" variant="outline" onClick={() => downloadBlob(content.blob, fileName)}>
                            <IconDownload />
                            Download
                        </Button>
                    </div>
                ) : (
                    <HogFilePreview key={selected.url} path={selected.path} text={content.text} />
                )}
                {confirmingDelete && (
                    <div className="flex items-center gap-2">
                        <span>Delete this file?</span>
                        <Button
                            disabled={busy}
                            onClick={async () => {
                                if (await run({ kind: 'DeleteFile', path: selected.path })) {
                                    setConfirming(undefined)
                                    onDeleted()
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
            {footer}
        </section>
    )
}
