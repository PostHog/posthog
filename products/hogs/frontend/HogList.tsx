import './hogsWorkspace.scss'

import { useValues } from 'kea'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { HogLoadError } from './HogLoadError'
import { HogPortrait } from './HogPortrait'
import { HogSectionSkeleton } from './HogSectionSkeleton'
import { hogsLogic } from './hogsLogic'

export function HogList({ project, archived = false }: { project: number; archived?: boolean }): JSX.Element {
    const { hogs: activeHogs, archivedHogs, error } = useValues(hogsLogic({ project }))
    const hogs = archived ? (activeHogs ? archivedHogs : null) : activeHogs
    if (!hogs) {
        return error ? <HogLoadError project={project} /> : <HogSectionSkeleton shape="hogs" label="Loading Hogs" />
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
