import { Fragment, memo } from 'react'

import { LemonDivider, Tooltip } from '@posthog/lemon-ui'

import { cn } from 'lib/utils/css-classes'

import { PLATFORM_LABELS, platformSupportSummary } from './platformSupportDetails'
import { PlatformSupportTooltipContent } from './PlatformSupportTooltipContent'
import { SUPPORT_STATUS_ICONS } from './supportStatusIcons'
import { PlatformSupport, PlatformSupportConfig } from './types'

type SupportedPlatformProps = {
    config: PlatformSupportConfig
}

function SupportedPlatform({ label, platform }: { label: string; platform: PlatformSupport | undefined }): JSX.Element {
    const summary = platformSupportSummary(platform)

    const node = (
        <div
            className={cn(
                summary.hasSupportedSdk ? 'bg-fill-success-highlight' : 'bg-fill-warning-highlight',
                'px-1 py-0.5 h-full flex items-center gap-1',
                { 'cursor-help': summary.hasDetails }
            )}
        >
            {SUPPORT_STATUS_ICONS[summary.status]} {label}
        </div>
    )
    if (!summary.hasDetails) {
        return node
    }

    return (
        <Tooltip delayMs={200} interactive title={<PlatformSupportTooltipContent label={label} summary={summary} />}>
            {node}
        </Tooltip>
    )
}

export const SupportedPlatforms = memo(function SupportedPlatforms({
    config,
}: SupportedPlatformProps): JSX.Element | null {
    const platforms = Object.keys(config) as Array<keyof PlatformSupportConfig>
    if (platforms.length === 0) {
        return null
    }

    return (
        <div className="text-xs inline-flex flex-row bg-primary items-center border overflow-hidden w-fit">
            <Tooltip delayMs={200} title="We support lots of platforms! But not every feature works everywhere (yet)">
                <span className="px-1 py-0.5 font-semibold cursor-help">Supported platforms:</span>
            </Tooltip>
            {platforms.map((platform) => (
                <Fragment key={platform}>
                    <LemonDivider vertical className="h-full" />
                    <SupportedPlatform platform={config[platform]} label={PLATFORM_LABELS[platform]} />
                </Fragment>
            ))}
        </div>
    )
})
