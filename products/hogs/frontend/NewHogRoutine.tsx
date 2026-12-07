import './hogWork.scss'

import { useAsyncActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useRef, useState } from 'react'

import { Button } from '@posthog/quill'

import { useEventListener } from 'lib/hooks/useEventListener'

import { hogCommandLogic } from './hogCommandLogic'
import { HogComposerFrame } from './HogComposerFrame'
import { HogModelPicker } from './HogModelPicker'
import { type HogSectionProps, hogUrl } from './hogSections'
import { failureMessage } from './replica'

export function NewHogRoutine(props: HogSectionProps): JSX.Element {
    const commandLogic = hogCommandLogic({ project: props.project, hog: props.hog, intent: 'new-routine' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [prompt, setPrompt] = useState('')
    const [modelError, setModelError] = useState('')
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
    const chooseModel = async (action: () => Promise<void>): Promise<void> => {
        setModelError('')
        try {
            await action()
        } catch (err) {
            setModelError(failureMessage(err, 'Could not save this change. Try again.'))
        }
    }
    const create = async (): Promise<void> => {
        if (
            prompt.trim() &&
            (await run({
                kind: 'Chat',
                message_id: crypto.randomUUID(),
                task_id: crypto.randomUUID(),
                text: 'Create a PostHog workflow for this Hog: ' + prompt.trim(),
            }))
        ) {
            router.actions.push(hogUrl(props.hog))
        }
    }
    return (
        <section className="HogsCreateForm">
            <p>
                A routine follows fixed steps and always returns a result. The Hog sets it up as a PostHog workflow and
                reports back in chat.
            </p>
            <HogComposerFrame
                value={prompt}
                onChange={setPrompt}
                onSubmit={() => void create()}
                placeholder="Describe the routine and when it should run"
                busy={busy}
                submitLabel="Create routine"
                textAreaRef={field}
                meta={<HogModelPicker project={props.project} hog={props.hog} perform={chooseModel} />}
                actions={
                    <Button size="sm" disabled={busy} onClick={() => props.onItem(null)}>
                        <kbd>Esc</kbd> Cancel
                    </Button>
                }
            />
            {(error || modelError) && <p role="alert">{error || modelError}</p>}
        </section>
    )
}
