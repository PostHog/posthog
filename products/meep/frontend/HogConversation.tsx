import { useActions, useValues } from 'kea'

import { Button } from '@posthog/quill'

import { HogForm } from './HogForm'
import { HogPortrait } from './HogPortrait'
import { meepLogic } from './meepLogic'
import { conversation } from './replica'

export function HogConversation({ project, hog }: { project: number; hog: string }): JSX.Element {
    const logic = meepLogic({ project })
    const { hogs, error } = useValues(logic)
    const { refresh } = useActions(logic)
    if (!hogs) {
        return error ? (
            <div role="alert">
                {error} <Button onClick={refresh}>Retry</Button>
            </div>
        ) : (
            <p role="status">Loading conversation…</p>
        )
    }
    const snapshot = hogs[hog]
    if (!snapshot) {
        return <p>This Hog is unavailable in this project.</p>
    }
    const messages = conversation(snapshot)
    const waiting = messages.at(-1)?.waiting ?? false
    return (
        <>
            <header>
                <div className="flex items-center gap-3">
                    <HogPortrait topic={snapshot.state.topic} size={64} />
                    <h1 className="m-0">{snapshot.state.topic.name}</h1>
                </div>
                <p className="whitespace-pre-wrap text-muted">{snapshot.state.topic.mission}</p>
            </header>
            <section className="flex flex-col gap-3" aria-label="Conversation">
                {messages.map((message) => (
                    <article
                        key={message.id}
                        className={
                            message.fromUser ? 'ms-8 self-end rounded-lg bg-fill-secondary px-4 py-2' : 'me-8 py-2'
                        }
                    >
                        <strong>{message.author}</strong>
                        <p className="m-0 mt-1 whitespace-pre-wrap break-words">{message.text}</p>
                    </article>
                ))}
                {waiting && (
                    <p role="status" className="text-muted">
                        Waiting for a reply…
                    </p>
                )}
            </section>
            {error && <p role="alert">{error}</p>}
            <HogForm project={project} hog={hog} waiting={waiting} onSaved={refresh} />
        </>
    )
}
