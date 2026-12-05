import './hogWork.scss'

import { useAsyncActions, useValues } from 'kea'

import { Button } from '@posthog/quill'

import { hogCommandLogic } from './hogCommandLogic'
import { HogFloat } from './HogFloat'

export function HogArchived({ project, hog }: { project: number; hog: string }): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'archived' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    return (
        <section className="HogsWorkZero">
            <HogFloat size={140} />
            <h3>This Hog is archived</h3>
            <p>It does not run, read its sources or send reports. Restore it to keep working.</p>
            <Button
                variant="outline"
                disabled={busy}
                data-attr="hogs-archived-restore"
                onClick={() => void run({ kind: 'UnarchiveTopic' })}
            >
                Restore Hog
            </Button>
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
        </section>
    )
}
