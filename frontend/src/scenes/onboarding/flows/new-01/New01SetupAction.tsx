import { useValues } from 'kea'

import { Button } from '@posthog/quill'

import { ProductSetupStatus } from 'lib/components/ProductEmptyState/types'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

export function New01SetupAction({
    title,
    description,
    label,
    to,
    dataAttr,
    resourceType,
    accessLevel = AccessControlLevel.Editor,
    disabledReason,
    status,
}: {
    title: string
    description: string
    label: string
    to: string
    dataAttr: string
    resourceType?: AccessControlResourceType
    accessLevel?: AccessControlLevel
    disabledReason?: string | null
    status?: { state: ProductSetupStatus; label: string }
}): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const accessDisabledReason = resourceType
        ? getAccessControlDisabledReason(
              resourceType,
              accessLevel,
              resourceType === AccessControlResourceType.Project ? currentTeam?.user_access_level : undefined
          )
        : null

    return (
        <div className="flex flex-wrap items-start justify-between gap-4 mb-3 rounded-md border border-border bg-card p-4 last:mb-0">
            <div className="min-w-0 flex-1 basis-64">
                <h3 className="mb-1 text-base font-semibold">{title}</h3>
                <p className="mb-0 text-secondary">{description}</p>
            </div>
            <div className="flex flex-col items-end gap-1">
                <Button
                    variant="outline"
                    render={<LinkPrimitive to={urls.currentProject(to)} target="_blank" />}
                    disabledReason={disabledReason ?? accessDisabledReason}
                    data-attr={dataAttr}
                >
                    {label}
                </Button>
                {status && status.state !== 'needs-setup' && (
                    <span className="text-xs text-secondary" role="status">
                        {status.state === 'loading'
                            ? 'Checking…'
                            : status.state === 'unknown'
                              ? 'Could not check status'
                              : status.label}
                    </span>
                )}
            </div>
        </div>
    )
}
