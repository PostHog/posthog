import { ApiConfig } from 'lib/api'

import type { OrganizationMemberType } from '~/types'

import { membersList } from 'products/platform_features/frontend/generated/api'
import type {
    MembersListParams,
    OrganizationMemberApi,
} from 'products/platform_features/frontend/generated/api.schemas'

const PAGINATION_LIMIT = 200

export async function loadMembers(
    params: MembersListParams & { updated_after?: string }
): Promise<OrganizationMemberType[] | null> {
    const organizationId = ApiConfig.getCurrentOrganizationId()
    const members: OrganizationMemberApi[] = []
    for (;;) {
        const page = await membersList(organizationId, {
            ...params,
            limit: PAGINATION_LIMIT,
            offset: members.length,
        })
        if (ApiConfig.getCurrentOrganizationId() !== organizationId) {
            return null
        }
        members.push(...page.results)
        if (!page.next || page.results.length === 0) {
            // Keep the existing consumer type until the generated user schema describes hedgehog_config.
            return members as unknown as OrganizationMemberType[]
        }
    }
}
