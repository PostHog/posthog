import { useState } from 'react'

import { IconStopFilled } from '@posthog/icons'
import { Button, Spinner } from '@posthog/quill'

import api from 'lib/api'

import { failureMessage, replicaUrl } from './replica'

export function HogChatRun({
    project,
    hog,
    thread,
    refresh,
}: {
    project: number
    hog: string
    thread: string
    refresh: () => void
}): JSX.Element {
    const [stopping, setStopping] = useState(false)
    const [error, setError] = useState('')
    return (
        <div>
            <Button
                variant="secondary"
                size="icon"
                className="HogsChatComposer__send"
                aria-label="Stop answering"
                tooltip="Stop answering"
                disabled={stopping}
                aria-busy={stopping || undefined}
                onClick={async () => {
                    setStopping(true)
                    setError('')
                    try {
                        await api.create(
                            `${replicaUrl(project)}/topics/${encodeURIComponent(hog)}/threads/${encodeURIComponent(thread)}/stop/`
                        )
                        refresh()
                    } catch (failure) {
                        setError(failureMessage(failure, 'Could not stop the answer. Try again.'))
                    } finally {
                        setStopping(false)
                    }
                }}
            >
                {stopping ? <Spinner /> : <IconStopFilled className="size-2.5" />}
            </Button>
            {error && <p role="alert">{error}</p>}
        </div>
    )
}
