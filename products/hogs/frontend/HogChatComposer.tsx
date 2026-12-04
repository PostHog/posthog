import './hogChat.scss'

import { useActions, useValues } from 'kea'
import { type ClipboardEventHandler, type ReactNode, type RefObject, useEffect, useRef, useState } from 'react'

import { IconDocument, IconFolder, IconPlus, IconUpload } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Chip,
    ChipClose,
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

import { attachExisting, type ChatAttachment, listChatFiles, uploadChatFile } from './chatFiles'
import { HogMentionable, HogMentionMenu } from './HogMentionMenu'
import { HogModelPicker } from './HogModelPicker'
import { hogsLogic } from './hogsLogic'
import { type CommandEnvelope, submitCommand } from './replica'
import { hogsStorageKey } from './storageKey'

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

function draftStorageKey(project: number, scope: string): string {
    return hogsStorageKey('sessionStorage', `hogs.chatDraft.${project}.${scope}`)
}

function readDraft(project: number, scope: string): string {
    try {
        return sessionStorage.getItem(draftStorageKey(project, scope)) ?? ''
    } catch {
        return ''
    }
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
    refresh,
    draft,
    mentionables,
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
    refresh: () => void
    draft: string
    mentionables: HogMentionable[]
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
    const { queuedChats } = useValues(logic)
    const { setQueuedChat, flushQueuedChats, steerQueuedChat } = useActions(logic)
    const queued = queuedChats[hog]
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const lock = useRef(false)
    const picker = useRef<HTMLInputElement>(null)
    const field = useRef<HTMLTextAreaElement>(null)
    const pending = useRef<{ text: string; envelope: CommandEnvelope }>()
    useEffect(() => {
        if (draft) {
            field.current?.focus()
        }
    }, [draft])

    async function perform(action: () => Promise<void>): Promise<void> {
        if (lock.current) {
            return
        }
        lock.current = true
        setBusy(true)
        setError('')
        try {
            await action()
        } catch (failure) {
            setError(failure instanceof Error ? failure.message : 'Something went wrong. Try again.')
        } finally {
            lock.current = false
            setBusy(false)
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
                if (fullText.length > 32000) {
                    throw new Error('Shorten your message or remove an attachment to stay within 32,000 characters.')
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
                              text: [String(queued.envelope.command.text), pending.current.envelope.command.text].join(
                                  '\n\n'
                              ),
                          },
                      }
                    : pending.current.envelope
                setQueuedChat(hog, { status: 'queued', envelope })
            } else {
                await submitCommand(project, pending.current.envelope)
            }
            pending.current = undefined
            setText('')
            setAttachments([])
            setPaths(undefined)
            refresh()
            onSent?.()
        })
        field.current?.focus()
    }

    function add(file: ChatAttachment): void {
        setAttachments((current) => [...current.filter((item) => item.path !== file.path), file])
    }

    function upload(files: File[]): void {
        void perform(async () => {
            for (const file of files) {
                add(await uploadChatFile(project, hog, file))
            }
        })
    }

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
                <QueuedMessageList
                    messages={[{ id: queued.envelope.id, content: String(queued.envelope.command.text) }]}
                    onUpdate={(_, content) =>
                        setQueuedChat(hog, {
                            ...queued,
                            status: 'queued',
                            error: undefined,
                            envelope: { ...queued.envelope, command: { ...queued.envelope.command, text: content } },
                        })
                    }
                    onRemove={() => setQueuedChat(hog, null)}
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
                <HogMentionMenu text={text} hogs={mentionables} textAreaRef={field} onSelect={setText} />
            </div>
            <HogComposerFrame
                value={text}
                onChange={(value) => setText(value.slice(0, 32000))}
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
                            {attachments.map(({ path }) => (
                                <Chip key={path} className="max-w-full">
                                    <IconDocument />
                                    <span className="truncate">{path}</span>
                                    <ChipClose
                                        type="button"
                                        disabled={busy}
                                        aria-label={`Remove ${path}`}
                                        onClick={() => setAttachments(attachments.filter((file) => file.path !== path))}
                                    />
                                </Chip>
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
                                                        })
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
