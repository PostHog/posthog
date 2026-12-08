import { IconMessage } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'

import { HogFunctionIcon } from 'scenes/hog-functions/configuration/HogFunctionIcon'

import { DestinationTypeEnumApi } from '../generated/api.schemas'

const DESTINATION_ICON_SRC: Partial<Record<DestinationTypeEnumApi, string>> = {
    [DestinationTypeEnumApi.Slack]: '/static/services/slack.png',
    [DestinationTypeEnumApi.Teams]: '/static/services/microsoft-teams.png',
    [DestinationTypeEnumApi.Discord]: '/static/services/discord.png',
    [DestinationTypeEnumApi.Pagerduty]: '/static/services/pagerduty.png',
    [DestinationTypeEnumApi.Webhook]: '/static/services/webhook.svg',
    [DestinationTypeEnumApi.IncidentIo]: '/static/services/incident_io.png',
}

export const DESTINATION_LABEL: Record<DestinationTypeEnumApi, string> = {
    [DestinationTypeEnumApi.Slack]: 'Slack',
    [DestinationTypeEnumApi.Teams]: 'Microsoft Teams',
    [DestinationTypeEnumApi.Discord]: 'Discord',
    [DestinationTypeEnumApi.Pagerduty]: 'PagerDuty',
    [DestinationTypeEnumApi.Webhook]: 'Webhook',
    [DestinationTypeEnumApi.IncidentIo]: 'incident.io',
    [DestinationTypeEnumApi.Email]: 'Email',
    [DestinationTypeEnumApi.InApp]: 'In-app notification',
}

// Past this many logos the row grows too wide, so the rest collapse into a "+N" chip.
const MAX_STACKED_ICONS = 3

function DestinationTypeIcon({ type }: { type: DestinationTypeEnumApi }): JSX.Element {
    const src = DESTINATION_ICON_SRC[type]
    // Email and in-app notifications have no logo, so they share one generic icon.
    return src ? (
        <HogFunctionIcon src={src} size="small" />
    ) : (
        <span className="flex items-center justify-center w-[30px] h-[30px] text-2xl text-secondary">
            <IconMessage />
        </span>
    )
}

export function StackedDestinationIcons({ types }: { types: readonly DestinationTypeEnumApi[] }): JSX.Element | null {
    const uniqueTypes = Array.from(new Set(types))
    if (uniqueTypes.length === 0) {
        return null
    }
    const shown = uniqueTypes.slice(0, MAX_STACKED_ICONS)
    const hidden = uniqueTypes.length - shown.length
    return (
        <Tooltip title={uniqueTypes.map((type) => DESTINATION_LABEL[type] ?? type).join(', ')}>
            <span className="flex items-center gap-1">
                {/* Reversed so the first destination comes last in the DOM and paints on top of the others. */}
                <span className="flex flex-row-reverse items-center">
                    {[...shown].reverse().map((type, index) => (
                        <span
                            key={type}
                            className={`relative rounded bg-surface-primary ring-2 ring-surface-primary${
                                index < shown.length - 1 ? ' -ml-4' : ''
                            }`}
                        >
                            <DestinationTypeIcon type={type} />
                        </span>
                    ))}
                </span>
                {hidden > 0 ? (
                    <span className="flex items-center justify-center min-w-6 h-6 px-1 rounded-full bg-fill-highlight-100 text-xs font-semibold">
                        +{hidden}
                    </span>
                ) : null}
            </span>
        </Tooltip>
    )
}
