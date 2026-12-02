import { useValues } from 'kea'

import { Link } from 'lib/lemon-ui/Link'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { HogList } from './HogList'

export default function MeepSidebar(): JSX.Element {
    const { currentTeamId } = useValues(teamLogic)
    return (
        <nav className="flex flex-col gap-3 p-3" aria-label="Meep">
            <Link to={urls.meep()} data-attr="meep-workspace">
                Hogs
            </Link>
            {currentTeamId && <HogList project={currentTeamId} />}
        </nav>
    )
}
