import { useState } from 'react'

import { IconStopFilled } from '@posthog/icons'
import { Button, Spinner } from '@posthog/quill'

import { hogsV1StopThread } from './generated/api'
import { failureMessage } from './replica'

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
                        await hogsV1StopThread(String(project), encodeURIComponent(hog), encodeURIComponent(thread))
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
