import './hogWork.scss'

import { Button } from '@posthog/quill'

import { HogFloat } from './HogFloat'
import { useHogCommand } from './useHogCommand'

export function HogArchived({
    project,
    hog,
    onSettings,
}: {
    project: number
    hog: string
    onSettings: () => void
}): JSX.Element {
    const { run, busy, error } = useHogCommand(project, hog)
    return (
        <section className="HogsWorkZero">
            <HogFloat size={140} />
            <h3>This Hog is archived</h3>
            <p>It does not run, read its sources or send reports. Restore it to keep working.</p>
            <div className="flex gap-2">
                <Button variant="primary" disabled={busy} onClick={() => void run({ kind: 'UnarchiveTopic' })}>
                    Restore Hog
                </Button>
                <Button variant="outline" onClick={onSettings}>
                    Hog settings
                </Button>
            </div>
            {error && <p role="alert">{error}</p>}
        </section>
    )
}
