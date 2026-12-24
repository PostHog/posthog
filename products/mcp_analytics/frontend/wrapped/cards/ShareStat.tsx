import { IconBolt, IconCheckCircle, IconClock, IconTerminal, IconWrench } from '@posthog/icons'

import { BrandMark } from 'lib/components/BrandMark/BrandMark'
import { cn } from 'lib/utils/css-classes'

import { labMark, modelLab } from '../../aiLabs'
import { HarnessLogo } from '../../dashboard/harness'
import { type ShareTile, toolNameSize, wrappableToolName } from '../storyCards'

const STAT_ICONS = {
    calls: IconTerminal,
    tool: IconWrench,
    reliability: IconCheckCircle,
    rush_hour: IconClock,
    speed: IconBolt,
} as const

function StatIcon({ tile }: { tile: ShareTile }): JSX.Element {
    const Icon = tile.kind === 'app' || tile.kind === 'model' ? null : STAT_ICONS[tile.kind]
    return (
        <span className="flex size-6 shrink-0 items-center justify-center rounded-full bg-white text-black">
            {tile.kind === 'app' ? (
                <HarnessLogo category={tile.value} className="size-3.5" />
            ) : tile.kind === 'model' ? (
                <BrandMark name={labMark(modelLab(tile.value))} className="size-3.5" />
            ) : (
                Icon && <Icon className="size-3.5" />
            )}
        </span>
    )
}

// Tool, app and model names can be long, a versioned model id longer still, and "Wednesday 12 pm" is wider
// than its tile. The picture has no tooltip, so a value wraps instead of being cut off.
function valueClassName(tile: ShareTile): string {
    if (tile.kind === 'tool') {
        return cn(
            'line-clamp-3 font-mono [overflow-wrap:anywhere]',
            toolNameSize(tile.value, ['text-base', 'text-sm', 'text-xs'])
        )
    }
    if (tile.kind === 'app' || tile.kind === 'model' || tile.kind === 'rush_hour') {
        return cn(
            'line-clamp-2 font-semibold [overflow-wrap:anywhere]',
            toolNameSize(tile.value, ['text-base', 'text-base', 'text-sm'])
        )
    }
    return 'truncate text-base font-semibold'
}

/** One stat on a share poster: its icon, its label, and its value. The poster places it in its own grid. */
export function ShareStat({ tile, className }: { tile: ShareTile; className?: string }): JSX.Element {
    return (
        <div className={cn('flex min-w-0 items-center gap-2.5', className)}>
            <StatIcon tile={tile} />
            <div className="min-w-0">
                <dt className="text-xs">{tile.label}</dt>
                <dd className={cn('m-0', valueClassName(tile))} title={tile.value}>
                    {tile.kind === 'tool' ? wrappableToolName(tile.value) : tile.value}
                </dd>
            </div>
        </div>
    )
}
