import './hogsWorkspace.scss'

import { useState } from 'react'

import { Button, Input } from '@posthog/quill'

import { LemonModal } from 'lib/lemon-ui/LemonModal'

import { hogColors, HogPortrait, portraitSlugs } from './HogPortrait'
import { HogSnapshot } from './replica'
import { useHogCommand } from './useHogCommand'

export function HogSettings({
    snapshot,
    project,
    onClose,
    onLeave,
}: {
    snapshot: HogSnapshot
    project: number
    onClose: () => void
    onLeave: () => void
}): JSX.Element {
    const { topic } = snapshot.state
    const [name, setName] = useState(topic.name)
    const [confirm, setConfirm] = useState(false)
    const { run, busy, error } = useHogCommand(project, topic.id)
    const currentSlug = topic.icon?.hedgehog ?? portraitSlugs[parseInt(topic.id.slice(0, 2), 16) % 16]
    const currentColor = topic.icon?.color ?? hogColors[parseInt(topic.id.slice(2, 6), 16) % 7]
    const changeIcon = (hedgehog: string, color: string): void => {
        void run({ kind: 'SetTopicIcon', icon: { hedgehog, color } })
    }
    const leave = async (kind: string): Promise<void> => {
        if (await run({ kind })) {
            onLeave()
        }
    }
    return (
        <LemonModal isOpen onClose={onClose} title={topic.name} width={460}>
            <div className="HogsSection" data-quill>
                {error && <p role="alert">{error}</p>}
                <form
                    onSubmit={async (e) => {
                        e.preventDefault()
                        if (await run({ kind: 'RenameTopic', name: name.trim() })) {
                            onClose()
                        }
                    }}
                >
                    <label>
                        Hog name
                        <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={255} required />
                    </label>
                    <div className="HogsActions">
                        <Button type="submit" disabled={busy || !name.trim() || name.trim() === topic.name}>
                            Rename Hog
                        </Button>
                    </div>
                </form>
                <div>
                    <h3>Appearance</h3>
                    <div className="HogsIconPicker">
                        {portraitSlugs.map((slug) => (
                            <button
                                type="button"
                                key={slug}
                                title={slug}
                                aria-label={slug}
                                aria-pressed={slug === currentSlug}
                                disabled={busy}
                                onClick={() => changeIcon(slug, currentColor)}
                            >
                                <HogPortrait
                                    topic={{ id: topic.id, icon: { hedgehog: slug, color: currentColor } }}
                                    size={38}
                                />
                            </button>
                        ))}
                    </div>
                </div>
                <div className="HogsActions">
                    <Button
                        disabled={busy}
                        onClick={() => void leave(snapshot.state.archived ? 'UnarchiveTopic' : 'ArchiveTopic')}
                    >
                        {snapshot.state.archived ? 'Restore from archive' : 'Archive Hog'}
                    </Button>
                    <Button disabled={busy} onClick={() => setConfirm(true)}>
                        Delete Hog…
                    </Button>
                </div>
                {confirm && (
                    <div role="alert">
                        <p>Delete {topic.name} and its work? This is permanent.</p>
                        <div className="HogsActions">
                            <Button onClick={() => setConfirm(false)}>Cancel</Button>
                            <Button disabled={busy} onClick={() => void leave('DeleteTopic')}>
                                Delete Hog
                            </Button>
                        </div>
                    </div>
                )}
            </div>
        </LemonModal>
    )
}
