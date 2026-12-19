import { IconKey } from 'lib/lemon-ui/icons'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'

import type { ServiceAccountApi } from '~/generated/core/api.schemas'
import type { ResourceType } from '~/layout/scenes/components/SceneTitleSection'

/** The service account page title's icon: the account's picture once it loads, a key until then. */
export function serviceAccountResourceType(account: ServiceAccountApi | null): ResourceType {
    if (!account) {
        return { type: 'service_account', forceIcon: <IconKey /> }
    }
    return {
        type: 'service_account',
        forceIcon: <ProfilePicture user={account.user} size="md" />,
        iconLeadsName: true,
    }
}
