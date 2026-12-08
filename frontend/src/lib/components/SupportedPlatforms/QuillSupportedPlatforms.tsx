import { Badge, Text, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { PLATFORM_LABELS, platformSupportSummary } from './platformSupportDetails'
import { PlatformSupportTooltipContent } from './PlatformSupportTooltipContent'
import { SUPPORT_STATUS_ICONS } from './supportStatusIcons'
import { PlatformSupport, PlatformSupportConfig } from './types'

function QuillSupportedPlatform({
    label,
    platform,
}: {
    label: string
    platform: PlatformSupport | undefined
}): JSX.Element {
    const summary = platformSupportSummary(platform)

    const badge = (
        <Badge variant={summary.hasSupportedSdk ? 'success' : 'warning'}>
            {SUPPORT_STATUS_ICONS[summary.status]}
            {label}
        </Badge>
    )

    if (!summary.hasDetails) {
        return badge
    }

    return (
        <Tooltip>
            <TooltipTrigger render={badge} />
            <TooltipContent>
                <PlatformSupportTooltipContent label={label} summary={summary} />
            </TooltipContent>
        </Tooltip>
    )
}

export function QuillSupportedPlatforms({ config }: { config: PlatformSupportConfig }): JSX.Element | null {
    const platforms = Object.keys(config) as Array<keyof PlatformSupportConfig>
    if (platforms.length === 0) {
        return null
    }

    return (
        <span className="inline-flex flex-wrap items-center gap-1 font-normal">
            <Tooltip>
                <TooltipTrigger
                    render={
                        <Text size="xs" variant="muted" className="m-0 cursor-help" render={<span />}>
                            Supported platforms:
                        </Text>
                    }
                />
                <TooltipContent>
                    We support lots of platforms! But not every feature works everywhere (yet)
                </TooltipContent>
            </Tooltip>
            {platforms.map((platform) => (
                <QuillSupportedPlatform key={platform} platform={config[platform]} label={PLATFORM_LABELS[platform]} />
            ))}
        </span>
    )
}
