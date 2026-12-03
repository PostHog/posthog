import './hogsWorkspace.scss'

import { useActions, useValues } from 'kea'

import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { HogLoading } from './HogLoading'
import { HogPortrait } from './HogPortrait'
import { hogsLogic } from './hogsLogic'

export function HogList({ project, archived = false }: { project: number; archived?: boolean }): JSX.Element {
    const { hogs: activeHogs, archivedHogs, error } = useValues(hogsLogic({ project }))
    const hogs = archived ? (activeHogs ? archivedHogs : null) : activeHogs
    const { refresh } = useActions(hogsLogic({ project }))
    if (error) {
        return (
            <div role="alert">
                Could not load Hogs. <Button onClick={refresh}>Retry</Button>
            </div>
        )
    }
    if (!hogs) {
        return <HogLoading label="Loading Hogs…" />
    }
    const topics = Object.values(hogs)
        .map((snapshot) => snapshot.state.topic)
        .sort((a, b) => a.name.localeCompare(b.name))
    return topics.length ? (
        <ul className="HogsHogList">
            {topics.map((hog) => (
                <li key={hog.id}>
                    <Link to={urls.hogsHog(hog.id)} title={hog.name}>
                        <HogPortrait topic={hog} size={34} />
                        <span>
                            <strong>{hog.name}</strong>
                            {hog.mission && <small>{hog.mission}</small>}
                        </span>
                    </Link>
                </li>
            ))}
        </ul>
    ) : (
        <p className="text-muted">{archived ? 'No archived Hogs.' : 'No Hogs yet.'}</p>
    )
}
