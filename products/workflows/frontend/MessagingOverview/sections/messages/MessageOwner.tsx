import { Tooltip } from '@posthog/lemon-ui'

import { Lettermark } from 'lib/lemon-ui/Lettermark'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'

import type { MinimalHedgehogConfig } from '~/types'

import type { MessagingOverviewCreatorApi } from 'products/workflows/frontend/generated/api.schemas'

import { ownerName } from '../../search/facets'

/** A hedgehog when the owner chose one, otherwise initials, so a table of owners loads no Gravatar images. */
export function MessageOwner({ owner }: { owner: MessagingOverviewCreatorApi | null }): JSX.Element {
    if (!owner) {
        return <span className="text-tertiary">-</span>
    }
    const name = ownerName(owner)
    return (
        <Tooltip title={<span className="ph-no-capture">{name}</span>}>
            <span className="ph-no-capture flex items-center gap-1.5 whitespace-nowrap" data-attr="messaging-hub-owner">
                {owner.hedgehog_config?.use_as_profile ? (
                    <ProfilePicture
                        user={{
                            first_name: owner.first_name,
                            last_name: owner.last_name,
                            hedgehog_config: owner.hedgehog_config as MinimalHedgehogConfig,
                        }}
                        size="sm"
                    />
                ) : (
                    <Lettermark name={name} index={owner.uuid} rounded />
                )}
                <span className="max-w-32 truncate text-secondary">{name}</span>
            </span>
        </Tooltip>
    )
}
