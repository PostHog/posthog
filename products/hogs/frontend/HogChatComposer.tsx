import './hogChat.scss'

import { useActions, useValues } from 'kea'
import {
    type ClipboardEventHandler,
    type KeyboardEvent,
    type ReactNode,
    type RefObject,
    useEffect,
    useRef,
    useState,
} from 'react'

import { IconDocument, IconFolder, IconPlus, IconUpload } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Chip,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSub,
    DropdownMenuSubContent,
    DropdownMenuSubTrigger,
    DropdownMenuTrigger,
} from '@posthog/quill'

import {
    COMPOSER_MENU_CLASS,
    Composer,
    QuillComposerLayout,
    QuillComposerSendButton,
} from 'products/posthog_ai/frontend/api/composer'
import { QueuedMessageList } from 'products/posthog_ai/frontend/api/primitives'

import {
    attachExisting,
    type ChatAttachment,
    deleteChatUpload,
    listChatFiles,
    unusedUploads,
    uploadChatFile,
} from './chatFiles'
import type { QueuedChat } from './chatQueueStorage'
import { HogAttachmentChip } from './HogAttachmentChip'
import { HogMentionMenu } from './HogMentionMenu'
import { HogModelPicker } from './HogModelPicker'
import { hogsLogic } from './hogsLogic'
import {
    type CommandEnvelope,
    failureMessage,
    HogNotice,
    joinedMessage,
    messageParts,
    sentText,
    submitCommand,
} from './replica'

export function HogComposerFrame({
    value,
    onChange,
    onSubmit,
    placeholder,
    busy,
    disabledReason,
    hasAttachments,
    submitLabel,
    controls,
    meta,
    chips,
    stop,
    textAreaRef,
    onPaste,
}: {
    value: string
    onChange: (text: string) => void
    onSubmit: () => void
    placeholder: string
    busy?: boolean
    disabledReason?: string
    hasAttachments?: boolean
    submitLabel?: string
    controls?: ReactNode
    meta?: ReactNode
    chips?: ReactNode
    stop?: ReactNode
    textAreaRef?: RefObject<HTMLTextAreaElement>
    onPaste?: ClipboardEventHandler<HTMLTextAreaElement>
}): JSX.Element {
    const group = useRef<HTMLDivElement>(null)
    const internalField = useRef<HTMLTextAreaElement>(null)
    const field = textAreaRef ?? internalField
    return (
        <Composer.Root
            value={value}
            onChange={onChange}
            onSubmit={onSubmit}
            loading={busy}
            disabled={busy}
            hasAttachments={hasAttachments}
            disabledReason={disabledReason}
            textAreaRef={field}
        >
            <QuillComposerLayout
                groupRef={group}
                textAreaRef={field}
                chips={chips}
                controls={controls}
                meta={meta}
                singleRow={!!meta}
                field={
                    <Composer.Field>
                        <Composer.Placeholder>{placeholder}</Composer.Placeholder>
                        <Composer.Textarea aria-label="Message" onPaste={onPaste} />
                    </Composer.Field>
                }
                send={stop ?? <QuillComposerSendButton data-attr="hogs-send" label={submitLabel} />}
            />
        </Composer.Root>
    )
}

const MAX_MESSAGE_LENGTH = 32000

function draftStorageKey(project: number, scope: string): string {
    return `hogs.chatDraft.${project}.${scope}`
}

function readDraft(project: number, scope: string): string {
    try {
        return sessionStorage.getItem(draftStorageKey(project, scope)) ?? ''
    } catch {
        return ''
    }
}

function uniqueByPath(files: ChatAttachment[]): ChatAttachment[] {
    return files.filter((file, index) => files.findIndex((other) => other.path === file.path) === index)
}

function withoutBlocks(text: string, blocks: string[]): string {
    return blocks
        .reduce((current, block) => {
            const joined = `\n\n${block}`
            return current.includes(joined) ? current.replace(joined, '') : current.replace(block, '')
        }, text)
        .trim()
}

function contextLabels(text: string): string[] {
    return messageParts(sentText(text))
        .context.split('\n\n')
        .filter((label) => label.startsWith('About the '))
}

function writeDraft(project: number, scope: string, text: string): void {
    try {
        if (text) {
            sessionStorage.setItem(draftStorageKey(project, scope), text)
        } else {
            sessionStorage.removeItem(draftStorageKey(project, scope))
        }
    } catch {
        return
    }
}

export function HogChatComposer({
    project,
    hog,
    waiting,
    draft,
    starters,
    stop,
    context,
    placeholder = 'Message this Hog',
    onSent,
    draftScope = hog,
}: {
    project: number
    hog: string
    waiting: boolean
    draft: string
    starters: string[]
    stop?: ReactNode
    context?: { label: string; text: () => string | Promise<string> }
    placeholder?: string
    onSent?: () => void
    draftScope?: string
}): JSX.Element {
    const [text, setTextState] = useState(() => draft || readDraft(project, draftScope))
    const setText = (value: string): void => {
        setTextState(value)
        writeDraft(project, draftScope, value)
    }
    const [attachments, setAttachments] = useState<ChatAttachment[]>([])
    const [paths, setPaths] = useState<string[]>()
    const logic = hogsLogic({ project })
    const { queuedChats, hogs } = useValues(logic)
    const { refresh, setQueuedChat, flushQueuedChats, steerQueuedChat } = useActions(logic)
    const queued = queuedChats[hog]
    const [queueEditor, setQueueEditor] = useState(0)
    const queueKey = `${queued?.envelope.id}:${queueEditor}`
    const [collapsedQueue, setCollapsedQueue] = useState<string | null>(null)
    const queueCollapsed = collapsedQueue === queueKey
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const lock = useRef(false)
    const uploads = useRef<File[]>([])
    const picker = useRef<HTMLInputElement>(null)
    const field = useRef<HTMLTextAreaElement>(null)
    const pending = useRef<{ text: string; envelope: CommandEnvelope }>()
    useEffect(() => {
        const textarea = field.current
        if (draft && textarea) {
            textarea.focus()
            const end = textarea.value.length
            textarea.setSelectionRange(end, end)
        }
    }, [draft])

    async function perform(
        action: () => Promise<void>,
        failed = 'Could not save this change. Try again.'
    ): Promise<void> {
        if (lock.current) {
            return
        }
        lock.current = true
        setBusy(true)
        setError('')
        try {
            await action()
        } catch (failure) {
            setError(failureMessage(failure, failed))
        } finally {
            lock.current = false
            setBusy(false)
            uploadQueued()
        }
    }

    const message = [text.trim(), ...attachments.map((file) => file.text)].filter(Boolean).join('\n\n')
    async function send(): Promise<void> {
        if (!message || queued?.status === 'sending') {
            return
        }
        await perform(async () => {
            if (pending.current?.text !== message) {
                const fullText = [text.trim(), await context?.text(), ...attachments.map((file) => file.text)]
                    .filter(Boolean)
                    .join('\n\n')
                if (fullText.length > MAX_MESSAGE_LENGTH) {
                    throw new HogNotice(
                        'Shorten your message or remove an attachment to stay within 32,000 characters.'
                    )
                }
                pending.current = {
                    text: message,
                    envelope: {
                        id: crypto.randomUUID(),
                        topic: hog,
                        command: {
                            kind: 'Chat',
                            text: fullText,
                            message_id: crypto.randomUUID(),
                            task_id: crypto.randomUUID(),
                        },
                    },
                }
            }
            if (waiting) {
                const envelope = queued
                    ? {
                          ...queued.envelope,
                          command: {
                              ...queued.envelope.command,
                              text: joinedMessage([
                                  messageParts(String(queued.envelope.command.text)),
                                  messageParts(String(pending.current.envelope.command.text)),
                              ]),
                          },
                      }
                    : pending.current.envelope
                setQueuedChat(hog, {
                    status: 'queued',
                    envelope,
                    attachments: [...(queued?.attachments ?? []), ...attachments],
                })
            } else {
                await submitCommand(project, pending.current.envelope)
            }
            pending.current = undefined
            setText('')
            setAttachments([])
            setPaths(undefined)
            refresh()
            onSent?.()
        }, 'Could not send your message. Try again.')
        field.current?.focus()
    }

    function add(file: ChatAttachment): void {
        setAttachments((current) => {
            const uploaded = file.uploaded || current.some((item) => item.path === file.path && item.uploaded)
            return [...current.filter((item) => item.path !== file.path), { ...file, uploaded }]
        })
    }

    async function discardUploads(paths: string[], attached: ChatAttachment[], queuedText: string): Promise<void> {
        const snapshot = hogs?.[hog]
        if (!snapshot) {
            return
        }
        const sent = snapshot.state.threads.flatMap((thread) => thread.messages.map((item) => item.text))
        const unused = unusedUploads(
            paths,
            attached.map((file) => file.path),
            [queuedText, ...sent]
        )
        try {
            for (const path of unused) {
                await deleteChatUpload(project, hog, path)
            }
        } catch (failure) {
            setError(failureMessage(failure, 'Could not delete a file you removed. Delete it in Files.'))
        } finally {
            if (unused.length) {
                refresh()
            }
        }
    }

    function uploadedPaths(files: ChatAttachment[] | undefined): string[] {
        return (files ?? []).filter((file) => file.uploaded).map((file) => file.path)
    }

    function removeAttachment(path: string): void {
        const removed = attachments.filter((file) => file.path === path)
        const rest = attachments.filter((file) => file.path !== path)
        setAttachments(rest)
        void discardUploads(uploadedPaths(removed), rest, String(queued?.envelope.command.text ?? ''))
    }

    function updateQueued(chat: QueuedChat, text: string, files: ChatAttachment[]): void {
        setQueuedChat(hog, {
            ...chat,
            status: 'queued',
            error: undefined,
            attachments: files,
            envelope: { ...chat.envelope, command: { ...chat.envelope.command, text } },
        })
    }

    function removeQueued(): void {
        if (!queued) {
            return
        }
        setQueuedChat(hog, null)
        if (queued.status === 'queued') {
            void discardUploads(uploadedPaths(queued.attachments), attachments, '')
        }
    }

    function removeQueuedAttachment(path: string): void {
        if (!queued) {
            return
        }
        const removed = (queued.attachments ?? []).filter((file) => file.path === path)
        const kept = (queued.attachments ?? []).filter((file) => file.path !== path)
        const text = withoutBlocks(
            String(queued.envelope.command.text),
            removed.map((file) => file.text)
        )
        if (!text) {
            removeQueued()
            return
        }
        updateQueued(queued, text, kept)
        if (queued.status === 'queued') {
            void discardUploads(uploadedPaths(removed), attachments, text)
        }
    }

    function saveQueuedBody(body: string): void {
        if (!queued) {
            return
        }
        const { context } = messageParts(String(queued.envelope.command.text))
        updateQueued(queued, joinedMessage([{ body: body.trim(), context }]), queued.attachments ?? [])
    }

    function saveQueuedOnEnter(event: KeyboardEvent<HTMLDivElement>): void {
        const target = event.target
        const inEditor = target instanceof HTMLTextAreaElement && !!target.closest('[data-attr="run-queue-editor"]')
        const modified = event.shiftKey || event.altKey || event.metaKey || event.ctrlKey
        const plainEnter = event.key === 'Enter' && !modified && !event.nativeEvent.isComposing
        if (!inEditor || !plainEnter) {
            return
        }
        event.preventDefault()
        if (!target.value.trim()) {
            return
        }
        saveQueuedBody(target.value)
        setQueueEditor((key) => key + 1)
        field.current?.focus()
    }

    function uploadQueued(): void {
        if (lock.current || !uploads.current.length) {
            return
        }
        void perform(async () => {
            try {
                for (let file = uploads.current.shift(); file; file = uploads.current.shift()) {
                    add(await uploadChatFile(project, hog, file))
                }
            } catch (failure) {
                uploads.current = []
                throw failure
            }
        }, 'Could not attach the file. Try again.')
    }

    function upload(files: File[]): void {
        uploads.current.push(...files)
        uploadQueued()
    }

    const queuedChips = queued
        ? [
              ...contextLabels(String(queued.envelope.command.text)).map((label) => (
                  <Chip key={label} className="max-w-full">
                      <span className="truncate">{label}</span>
                  </Chip>
              )),
              ...uniqueByPath(queued.attachments ?? []).map((file) => (
                  <HogAttachmentChip
                      key={file.path}
                      file={file}
                      disabled={queued.status === 'sending'}
                      onRemove={() => removeQueuedAttachment(file.path)}
                  />
              )),
          ]
        : []
    const showQueuedChips = queuedChips.length > 0 && !queueCollapsed

    return (
        <div
            className="HogsChatComposer"
            onDragOver={(event) => {
                if (event.dataTransfer.types.includes('Files')) {
                    event.preventDefault()
                }
            }}
            onDrop={(event) => {
                if (event.dataTransfer.files.length) {
                    event.preventDefault()
                    upload(Array.from(event.dataTransfer.files))
                }
            }}
        >
            {starters.length > 0 && !text && !queued && (
                <div data-quill className="mb-2 flex flex-wrap gap-1.5" role="group" aria-label="Suggested messages">
                    {starters.map((starter) => (
                        <Button
                            type="button"
                            key={starter}
                            size="sm"
                            variant="outline"
                            data-attr="hogs-starter"
                            onClick={() => {
                                setText(starter)
                                field.current?.focus()
                            }}
                        >
                            {starter}
                        </Button>
                    ))}
                </div>
            )}
            {queued && (
                <div
                    onKeyDownCapture={saveQueuedOnEnter}
                    onClickCapture={(event) => {
                        if ((event.target as HTMLElement).closest('[data-attr="run-queue-toggle"]')) {
                            setCollapsedQueue(queueCollapsed ? null : queueKey)
                        }
                    }}
                >
                    <QueuedMessageList
                        key={queueKey}
                        messages={[
                            {
                                id: queued.envelope.id,
                                content: messageParts(String(queued.envelope.command.text)).body,
                            },
                        ]}
                        onUpdate={(_, content) => saveQueuedBody(content)}
                        onRemove={removeQueued}
                        onSteer={() => {
                            if (waiting) {
                                steerQueuedChat(hog)
                            } else {
                                setQueuedChat(hog, { ...queued, status: 'queued', error: undefined })
                                flushQueuedChats()
                            }
                        }}
                        steerPending={queued.status === 'sending'}
                        hold={queued.status === 'failed' ? 'unconfirmed' : null}
                    />
                    {showQueuedChips && (
                        <div
                            data-quill
                            className="-mt-1 mb-2 flex flex-wrap gap-1"
                            role="group"
                            aria-label="Queued attachments"
                        >
                            {queuedChips}
                        </div>
                    )}
                </div>
            )}
            {(error || queued?.error) && (
                <Callout tone="destructive" role="alert" className="mb-2">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>{error || queued?.error}</CalloutDescription>
                    </CalloutContent>
                    {error && <CalloutClose type="button" onClick={() => setError('')} />}
                </Callout>
            )}
            <div className="HogsChatComposer__anchor">
                <HogMentionMenu project={project} hog={hog} text={text} textAreaRef={field} onSelect={setText} />
            </div>
            <HogComposerFrame
                value={text}
                onChange={(value) => {
                    const cut = value.length > MAX_MESSAGE_LENGTH
                    if (cut) {
                        setError('Text past 32,000 characters was cut. Send the rest in another message.')
                    }
                    setText(cut ? value.slice(0, MAX_MESSAGE_LENGTH) : value)
                }}
                onSubmit={() => void send()}
                busy={busy}
                placeholder={placeholder}
                hasAttachments={attachments.length > 0}
                submitLabel={waiting ? 'Queue message' : undefined}
                stop={waiting && !message ? stop : undefined}
                textAreaRef={field}
                onPaste={(event) => {
                    if (event.clipboardData.files.length) {
                        event.preventDefault()
                        upload(Array.from(event.clipboardData.files))
                    }
                }}
                chips={
                    (context || attachments.length > 0) && (
                        <>
                            {' '}
                            {context && (
                                <Chip className="max-w-full">
                                    <span className="truncate">{context.label}</span>
                                </Chip>
                            )}
                            {attachments.map((attachment) => (
                                <HogAttachmentChip
                                    key={attachment.path}
                                    file={attachment}
                                    disabled={busy}
                                    onRemove={() => removeAttachment(attachment.path)}
                                />
                            ))}
                        </>
                    )
                }
                controls={
                    <>
                        <input
                            type="file"
                            multiple
                            ref={picker}
                            hidden
                            onChange={(event) => {
                                upload(Array.from(event.target.files ?? []))
                                event.target.value = ''
                            }}
                        />
                        <DropdownMenu
                            onOpenChange={(open) => {
                                if (open) {
                                    setPaths(undefined)
                                    void listChatFiles(project, hog).then(setPaths, () => setPaths([]))
                                }
                            }}
                        >
                            <DropdownMenuTrigger
                                render={
                                    <Button type="button" size="icon-sm" aria-label="Add attachments" disabled={busy}>
                                        <IconPlus />
                                    </Button>
                                }
                            />
                            <DropdownMenuContent side="top" align="start" className={COMPOSER_MENU_CLASS}>
                                <DropdownMenuItem onClick={() => picker.current?.click()}>
                                    <IconUpload />
                                    Attach files
                                </DropdownMenuItem>
                                <DropdownMenuSub>
                                    <DropdownMenuSubTrigger>
                                        <IconFolder />
                                        Hog files
                                    </DropdownMenuSubTrigger>
                                    <DropdownMenuSubContent className={COMPOSER_MENU_CLASS}>
                                        {paths === undefined ? (
                                            <DropdownMenuItem disabled>Loading files…</DropdownMenuItem>
                                        ) : paths.length === 0 ? (
                                            <DropdownMenuItem disabled>No files yet</DropdownMenuItem>
                                        ) : (
                                            paths.map((path) => (
                                                <DropdownMenuItem
                                                    key={path}
                                                    onClick={() =>
                                                        void perform(async () => {
                                                            add(await attachExisting(project, hog, path))
                                                            field.current?.focus()
                                                        }, 'Could not attach the file. Try again.')
                                                    }
                                                >
                                                    <IconDocument />
                                                    <span className="max-w-72 truncate">{path}</span>
                                                </DropdownMenuItem>
                                            ))
                                        )}
                                    </DropdownMenuSubContent>
                                </DropdownMenuSub>
                            </DropdownMenuContent>
                        </DropdownMenu>
                    </>
                }
                meta={<HogModelPicker project={project} hog={hog} perform={perform} />}
            />
        </div>
    )
}
