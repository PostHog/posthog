import './meepWorkspace.scss'

import { useActions, useValues } from 'kea'

import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { HogLoading } from './HogLoading'
import { HogPortrait } from './HogPortrait'
import { meepLogic } from './meepLogic'

export function HogList({ project, archived = false }: { project: number; archived?: boolean }): JSX.Element {
    const { hogs: activeHogs, archivedHogs, error } = useValues(meepLogic({ project }))
    const hogs = archived ? (activeHogs ? archivedHogs : null) : activeHogs
    const { refresh } = useActions(meepLogic({ project }))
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
        <ul className="MeepHogList">
            {topics.map((hog) => (
                <li key={hog.id}>
                    <Link to={urls.meepHog(hog.id)} title={hog.name}>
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
