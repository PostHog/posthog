import { useValues } from 'kea'

import { flagSelectorLogic } from 'lib/components/flagSelectorLogic'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

/** A link to a flag by id, labeled with its key when the viewer may read the flag and with its id otherwise. */
export function LinkedFlagLink({ flagId, projectId }: { flagId: number; projectId?: number | null }): JSX.Element {
    const { flagKey } = useValues(flagSelectorLogic({ id: flagId, projectId }))
    return <Link to={urls.featureFlag(flagId)}>{flagKey || `#${flagId}`}</Link>
}
