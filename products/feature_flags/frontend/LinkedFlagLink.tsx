import { useValues } from 'kea'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { linkedFlagKeyLogic } from './linkedFlagKeyLogic'

/** A link to a flag by id, labeled with its key when the viewer may read the flag and with its id otherwise. */
export function LinkedFlagLink({ flagId }: { flagId: number }): JSX.Element {
    const { flagKey } = useValues(linkedFlagKeyLogic({ flagId }))
    return <Link to={urls.featureFlag(flagId)}>{flagKey ?? `#${flagId}`}</Link>
}
