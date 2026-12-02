import './hogChat.scss'

import { useActions, useValues } from 'kea'
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'

import { IconFolder, IconUpload } from '@posthog/icons'
import { Button, InputGroupTextarea } from '@posthog/quill'

import api from 'lib/api'
import { IconArrowUp } from 'lib/lemon-ui/icons'

import { QuillComposerLayout } from 'products/posthog_ai/frontend/api/composer'

import { attachExisting, type ChatAttachment, listChatFiles, uploadChatFile } from './chatFiles'
import { meepLogic } from './meepLogic'
import { type CommandEnvelope, replicaUrl, submitCommand } from './replica'
import { useMeepResource } from './useMeepResource'

interface Models {
    models: { id: string; name: string }[]
    selected: string | null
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
}): JSX.Element {
    const [text, setText] = useState(draft)
    const [attachments, setAttachments] = useState<ChatAttachment[]>([])
    const [paths, setPaths] = useState<string[]>()
    const logic = meepLogic({ project })
    const { queuedChats } = useValues(logic)
    const { setQueuedChat, flushQueuedChats } = useActions(logic)
    const queued = queuedChats[hog]
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const lock = useRef(false)
    const picker = useRef<HTMLInputElement>(null)
    const group = useRef<HTMLDivElement>(null)
    const field = useRef<HTMLTextAreaElement>(null)
    const pending = useRef<{ text: string; envelope: CommandEnvelope }>()
    const modelsUrl = `${replicaUrl(project)}/topics/${hog}/models/`
    const modelList = useMeepResource(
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
        if (!message || queued) {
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
                setQueuedChat(hog, { status: 'queued', envelope: pending.current.envelope })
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
        <form
            className="MeepChatComposer"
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
            onSubmit={(event) => {
                event.preventDefault()
                void send()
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
                <div role="status" className="flex items-center gap-2">
                    <span className="truncate">Queued: {String(queued.envelope.command.text).split('\n')[0]}</span>
                    {queued.status === 'failed' && (
                        <Button
                            type="button"
                            onClick={() => {
                                setError('')
                                setQueuedChat(hog, { ...queued, status: 'queued', error: undefined })
                                flushQueuedChats()
                            }}
                        >
                            Retry
                        </Button>
                    )}
                    <Button
                        type="button"
                        disabled={queued.status === 'sending'}
                        onClick={() => setQueuedChat(hog, null)}
                    >
                        Remove
                    </Button>
                </div>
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
            <QuillComposerLayout
                groupRef={group}
                textAreaRef={field}
                chips={
                    (context || attachments.length > 0) && (
                        <>
                            {' '}
                            {context && <span className="MeepChatComposer__subject">{context.label}</span>}{' '}
                            {attachments.map(({ path }) => (
                                <Button
                                    key={path}
                                    type="button"
                                    size="sm"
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
                field={
                    <div className="MeepChatComposer__field">
                        <InputGroupTextarea
                            ref={field}
                            aria-label="Message"
                            placeholder={placeholder}
                            rows={2}
                            maxLength={32000}
                            value={text}
                            readOnly={busy}
                            onChange={(event) => setText(event.target.value)}
                            onKeyDown={(event) => {
                                if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                                    event.preventDefault()
                                    void send()
                                }
                            }}
                            onPaste={(event) => {
                                if (event.clipboardData.files.length) {
                                    event.preventDefault()
                                    upload(Array.from(event.clipboardData.files))
                                }
                            }}
                        />
                    </div>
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
                        <Button
                            type="button"
                            size="icon-sm"
                            title="Attach files"
                            aria-label="Attach files"
                            disabled={busy}
                            onClick={() => picker.current?.click()}
                        >
                            <IconUpload />
                        </Button>
                        <Button
                            type="button"
                            size="sm"
                            disabled={busy}
                            title="Hog files"
                            aria-label="Hog files"
                            aria-expanded={paths !== undefined}
                            onClick={() => {
                                if (paths) {
                                    setPaths(undefined)
                                } else {
                                    void perform(async () => setPaths(await listChatFiles(project, hog)))
                                }
                            }}
                        >
                            <IconFolder />
                        </Button>
                        {models && (
                            <select
                                aria-label="Chat model"
                                disabled={busy}
                                value={models.selected ?? ''}
                                onChange={(event) => {
                                    const model = event.target.value || null
                                    void perform(async () => {
                                        await api.put<Models>(modelsUrl, { model, billing: 'posthog-gateway' })
                                        modelList.retry()
                                    })
                                }}
                            >
                                <option value="">Default model</option>
                                {models.models.map(({ id, name }) => (
                                    <option key={id} value={id}>
                                        {name}
                                    </option>
                                ))}
                            </select>
                        )}
                    </>
                }
                send={
                    waiting && !message ? (
                        stop
                    ) : (
                        <Button
                            type="submit"
                            size="icon-sm"
                            aria-label={waiting ? 'Queue message' : 'Send message'}
                            title={waiting ? 'Queue message' : 'Send message'}
                            className="MeepChatComposer__send"
                            variant="primary"
                            data-attr="meep-send"
                            disabled={busy || Boolean(queued) || !message}
                        >
                            <IconArrowUp />
                        </Button>
                    )
                }
            />
            {paths && (
                <div aria-label="Hog files" className="max-h-48 overflow-auto">
                    {paths.length ? (
                        paths.map((path) => (
                            <Button
                                type="button"
                                size="sm"
                                key={path}
                                disabled={busy}
                                onClick={() =>
                                    void perform(async () => {
                                        add(await attachExisting(project, hog, path))
                                        setPaths(undefined)
                                    })
                                }
                            >
                                {path}
                            </Button>
                        ))
                    ) : (
                        <p>No files yet.</p>
                    )}
                </div>
            )}
        </form>
    )
}
