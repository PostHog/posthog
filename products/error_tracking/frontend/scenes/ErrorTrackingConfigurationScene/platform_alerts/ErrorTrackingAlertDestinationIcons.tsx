import { IconNotification } from '@posthog/icons'
import { LemonTag, Tooltip } from '@posthog/lemon-ui'
import { Badge, Tooltip as QuillTooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { DestinationTypeEnumApi } from 'products/alerts_platform/frontend/generated/api.schemas'

const DESTINATIONS: Partial<Record<DestinationTypeEnumApi, { label: string; icon: string }>> = {
    slack: { label: 'Slack', icon: '/static/services/slack.png' },
    teams: { label: 'Microsoft Teams', icon: '/static/services/microsoft-teams.png' },
    discord: { label: 'Discord', icon: '/static/services/discord.png' },
    webhook: { label: 'Webhook', icon: '/static/services/webhook.svg' },
}

export function ErrorTrackingAlertDestinationIcons({
    types,
    enabled,
}: {
    types: readonly DestinationTypeEnumApi[]
    enabled: boolean
}): JSX.Element {
    const quill = useQuillSurface()
    if (!types.length) {
        return <span className={enabled ? 'text-warning' : 'text-muted'}>No direct destinations</span>
    }
    return (
        <div className="flex flex-wrap items-center gap-1.5">
            {types.map((type) => {
                const destination = DESTINATIONS[type]
                const label =
                    destination?.label ??
                    (type === 'email' ? 'Email' : type === 'in_app' ? 'In-app notification' : type)
                const icon = destination ? (
                    <img src={destination.icon} alt="" className="size-3.5 rounded-sm object-contain" />
                ) : (
                    <IconNotification className="text-sm" />
                )
                const iconProps = {
                    role: 'img',
                    'aria-label': label,
                    'data-attr': `platform-alert-destination-${type}`,
                }
                return quill ? (
                    <QuillTooltip key={type}>
                        <TooltipTrigger render={<Badge {...iconProps} />}>{icon}</TooltipTrigger>
                        <TooltipContent>{label}</TooltipContent>
                    </QuillTooltip>
                ) : (
                    <Tooltip key={type} title={label}>
                        <LemonTag {...iconProps}>{icon}</LemonTag>
                    </Tooltip>
                )
            })}
        </div>
    )
}
