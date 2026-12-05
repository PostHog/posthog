import './hogWork.scss'

import { useActions, useAsyncActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { IconPlus } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { useEventListener } from 'lib/hooks/useEventListener'

import { type ChatAttachment as ChatAttachmentFile, uploadChatFile } from './chatFiles'
import { HogAttachmentChip } from './HogAttachmentChip'
import { hogCommandLogic } from './hogCommandLogic'
import { HogComposerFrame } from './HogComposerFrame'
import { HogModelChoice, type HogModelSelection, useResolvedHogModel } from './HogModelChoice'
import { hogModelsLogic } from './hogModelsLogic'
import type { HogSectionProps } from './hogSections'
import { failureMessage } from './replica'

export function NewHogTask(props: HogSectionProps): JSX.Element {
    const commandLogic = hogCommandLogic({ project: props.project, hog: props.hog, intent: 'new-task' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const modelsLogic = hogModelsLogic({ project: props.project, hog: props.hog })
    const { models, modelsError } = useValues(modelsLogic)
    const { loadHogModels } = useActions(modelsLogic)
    const [brief, setBrief] = useState('')
    const [choice, setChoice] = useState<HogModelSelection>({ model: null, effort: null })
    const [files, setFiles] = useState<ChatAttachmentFile[]>([])
    const [uploading, setUploading] = useState(false)
    const [fileError, setFileError] = useState('')
    const preferred = { model: models?.selected ?? null, effort: models?.effort ?? null }
    const resolved = useResolvedHogModel(models?.models, choice, preferred)
    const picker = useRef<HTMLInputElement>(null)
    const field = useRef<HTMLTextAreaElement>(null)
    useEffect(() => {
        field.current?.focus()
    }, [])
    useEventListener('keydown', (event) => {
        if (event.key === 'Escape' && !event.defaultPrevented && !busy) {
            event.preventDefault()
            props.onItem(null)
        }
    })
    const disabled = busy || uploading || (!brief.trim() && !files.length)
    const submit = async (start: boolean): Promise<void> => {
        const text = [brief.trim(), ...files.map((f) => f.text)].filter(Boolean).join('\n\n')
        const sent = await run({
            kind: 'AddConfiguredTask',
            id: crypto.randomUUID(),
            start,
            title: (brief.trim() || files[0]?.path || 'Task').split('\n')[0].slice(0, 120),
            untitled: true,
            instructions: text,
            model: models ? resolved.model : null,
            reasoning_effort: models ? resolved.effort : null,
            billing: 'posthog-gateway',
        })
        if (sent?.kind === 'AddConfiguredTask') {
            props.onItem(start ? sent.id : null)
        }
    }
    const running = props.item === 'new-running'
    const failure = error || fileError
    return (
        <section className="HogsCreateForm">
            <p>{running ? 'It starts as soon as you add it.' : 'It waits in To do until you start it.'}</p>
            <input
                type="file"
                multiple
                hidden
                ref={picker}
                onChange={async (e) => {
                    const picked = Array.from(e.target.files ?? [])
                    e.target.value = ''
                    setUploading(true)
                    setFileError('')
                    try {
                        for (const file of picked) {
                            const attachment = await uploadChatFile(props.project, props.hog, file)
                            setFiles((prev) => [...prev, attachment])
                        }
                    } catch (err) {
                        setFileError(failureMessage(err, 'Could not upload the file. Try again.'))
                    } finally {
                        setUploading(false)
                    }
                }}
            />
            <HogComposerFrame
                value={brief}
                onChange={setBrief}
                onSubmit={() => void submit(running)}
                placeholder="What should this task do?"
                busy={busy || uploading}
                hasAttachments={files.length > 0}
                submitLabel={running ? 'Start task' : 'Queue task'}
                textAreaRef={field}
                chips={
                    files.length > 0 && (
                        <>
                            {files.map((f) => (
                                <HogAttachmentChip
                                    key={f.path}
                                    file={f}
                                    onRemove={() => setFiles((prev) => prev.filter((item) => item !== f))}
                                />
                            ))}
                        </>
                    )
                }
                controls={
                    <Button
                        type="button"
                        size="icon-sm"
                        aria-label="Attach files"
                        tooltip="Attach files"
                        disabled={uploading || busy}
                        onClick={() => picker.current?.click()}
                    >
                        <IconPlus />
                    </Button>
                }
                meta={
                    <HogModelChoice
                        models={models?.models}
                        error={modelsError ?? undefined}
                        onRetry={loadHogModels}
                        value={choice}
                        preferred={preferred}
                        onChange={setChoice}
                    />
                }
                actions={
                    <>
                        <Button size="sm" disabled={busy} onClick={() => props.onItem(null)}>
                            <kbd>Esc</kbd> Cancel
                        </Button>
                        <Button size="sm" disabled={disabled} onClick={() => void submit(!running)}>
                            {running ? 'Queue instead' : 'Start now'}
                        </Button>
                    </>
                }
            />
            {failure && <p role="alert">{failure}</p>}
        </section>
    )
}
