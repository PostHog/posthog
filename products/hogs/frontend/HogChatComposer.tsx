import './hogChat.scss'

import { useActions, useValues } from 'kea'
import {
    type ClipboardEventHandler,
    type ReactNode,
    type RefObject,
    useCallback,
    useEffect,
    useRef,
    useState,
} from 'react'

import { IconChevronDown, IconDocument, IconFolder, IconPlus, IconUpload } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuTrigger,
} from '@posthog/quill'

import api from 'lib/api'

import { Composer, QuillComposerLayout, QuillComposerSendButton } from 'products/posthog_ai/frontend/api/composer'
import { QueuedMessageList } from 'products/posthog_ai/frontend/api/primitives'

import { attachExisting, type ChatAttachment, listChatFiles, uploadChatFile } from './chatFiles'
import { hogsLogic } from './hogsLogic'
import { type CommandEnvelope, replicaUrl, submitCommand } from './replica'
import { hogsStorageKey } from './storageKey'
import { useHogsResource } from './useHogsResource'

interface Models {
    models: { id: string; name: string }[]
    selected: string | null
}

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
    hogNames,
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
    hogNames: string[]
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
    const modelsUrl = `${replicaUrl(project)}/topics/${hog}/models/`
    const modelList = useHogsResource(
        useCallback((signal: AbortSignal) => api.get<Models>(modelsUrl, { signal }), [modelsUrl])
    )
    const models = modelList.value
    const mention = /@([^@\n]*)$/.exec(text)
    const matches =
        mention && !mention[1].endsWith(' ')
            ? hogNames.filter((name) => name.toLowerCase().startsWith(mention[1].toLowerCase())).slice(0, 8)
            : []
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
            setPaths(undefined)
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
            {starters.length > 0 && !text && (
                <div className="mb-3 flex flex-wrap gap-2">
                    {starters.map((starter) => (
                        <Button
                            type="button"
                            key={starter}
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
            {modelList.error && (
                <p role="alert">
                    Could not load chat models.{' '}
                    <Button type="button" onClick={modelList.retry}>
                        Retry
                    </Button>
                </p>
            )}
            {(error || queued?.error) && (
                <p role="alert" className="text-danger">
                    {error || queued?.error}
                </p>
            )}
            {matches.length > 0 && mention && (
                <div className="mb-1 flex flex-wrap gap-1">
                    {matches.map((name) => (
                        <Button
                            key={name}
                            type="button"
                            onClick={() => {
                                setText(text.slice(0, mention.index) + '@' + name + ' ')
                                field.current?.focus()
                            }}
                        >
                            @{name}
                        </Button>
                    ))}
                </div>
            )}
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
                            {context && <span className="HogsChatComposer__subject">{context.label}</span>}{' '}
                            {attachments.map(({ path }) => (
                                <Button
                                    key={path}
                                    type="button"
                                    size="sm"
                                    variant="outline"
                                    disabled={busy}
                                    aria-label={`Remove ${path}`}
                                    onClick={() => setAttachments(attachments.filter((file) => file.path !== path))}
                                >
                                    {path} ×
                                </Button>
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
                        <DropdownMenu>
                            <DropdownMenuTrigger
                                render={
                                    <Button type="button" size="icon-sm" aria-label="Add attachments" disabled={busy}>
                                        <IconPlus />
                                    </Button>
                                }
                            />
                            <DropdownMenuContent side="top" align="start">
                                <DropdownMenuItem onClick={() => picker.current?.click()}>
                                    <IconUpload />
                                    Attach files
                                </DropdownMenuItem>
                                <DropdownMenuItem
                                    onClick={() =>
                                        void perform(async () => setPaths(await listChatFiles(project, hog)))
                                    }
                                >
                                    <IconFolder />
                                    Hog files
                                </DropdownMenuItem>
                            </DropdownMenuContent>
                        </DropdownMenu>
                        {models && (
                            <DropdownMenu>
                                <DropdownMenuTrigger
                                    render={
                                        <Button type="button" size="sm" aria-label="Chat model" disabled={busy}>
                                            {models.models.find((m) => m.id === models.selected)?.name ??
                                                'Default model'}
                                            <IconChevronDown />
                                        </Button>
                                    }
                                />
                                <DropdownMenuContent side="top" align="start" className="max-h-80 overflow-y-auto">
                                    <DropdownMenuRadioGroup
                                        value={models.selected ?? ''}
                                        onValueChange={(selected) =>
                                            void perform(async () => {
                                                await api.put<Models>(modelsUrl, {
                                                    model: selected || null,
                                                    billing: 'posthog-gateway',
                                                })
                                                modelList.retry()
                                            })
                                        }
                                    >
                                        <DropdownMenuRadioItem value="">Default model</DropdownMenuRadioItem>
                                        {models.models.map((model) => (
                                            <DropdownMenuRadioItem key={model.id} value={model.id}>
                                                {model.name}
                                            </DropdownMenuRadioItem>
                                        ))}
                                    </DropdownMenuRadioGroup>
                                </DropdownMenuContent>
                            </DropdownMenu>
                        )}
                    </>
                }
            />
            {paths && (
                <div
                    role="group"
                    aria-label="Hog files"
                    className="HogsHogFilePicker"
                    onKeyDown={(event) => {
                        if (event.key === 'Escape') {
                            event.preventDefault()
                            setPaths(undefined)
                            field.current?.focus()
                        }
                    }}
                >
                    <header>
                        <strong>Attach a Hog file</strong>
                        <Button
                            type="button"
                            size="sm"
                            onClick={() => {
                                setPaths(undefined)
                                field.current?.focus()
                            }}
                        >
                            Close
                        </Button>
                    </header>
                    {paths.length ? (
                        paths.map((path, index) => (
                            <button
                                type="button"
                                key={path}
                                autoFocus={index === 0}
                                disabled={busy}
                                onClick={() =>
                                    void perform(async () => {
                                        add(await attachExisting(project, hog, path))
                                        setPaths(undefined)
                                        field.current?.focus()
                                    })
                                }
                            >
                                <IconDocument />
                                <span>{path}</span>
                            </button>
                        ))
                    ) : (
                        <p>No files yet.</p>
                    )}
                </div>
            )}
        </div>
    )
}
