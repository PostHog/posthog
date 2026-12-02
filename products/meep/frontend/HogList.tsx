import { useActions, useValues } from 'kea'

import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { HogPortrait } from './HogPortrait'
import { meepLogic } from './meepLogic'

export function HogList({ project }: { project: number }): JSX.Element {
    const { hogs, error } = useValues(meepLogic({ project }))
    const { refresh } = useActions(meepLogic({ project }))
    if (error) {
        return (
            <div role="alert">
                Could not load Hogs. <Button onClick={refresh}>Retry</Button>
            </div>
        )
    }
    if (!hogs) {
        return <p role="status">Loading Hogs…</p>
    }
    const topics = Object.values(hogs)
        .map((snapshot) => snapshot.state.topic)
        .sort((a, b) => a.name.localeCompare(b.name))
    return topics.length ? (
        <ul className="m-0 list-none space-y-1 p-0">
            {topics.map((hog) => (
                <li key={hog.id}>
                    <Link
                        to={urls.meepHog(hog.id)}
                        className="flex items-center gap-2 rounded px-2 py-1 hover:bg-fill-secondary"
                        title={hog.name}
                    >
                        <HogPortrait topic={hog} size={34} />
                        <span className="truncate">{hog.name}</span>
                    </Link>
                </li>
            ))}
        </ul>
    ) : (
        <p className="text-muted">No Hogs yet.</p>
    )
}
