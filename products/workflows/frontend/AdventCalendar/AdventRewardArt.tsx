import { cn } from 'lib/utils/css-classes'

import type { AdventReward } from './adventContent'

export interface AdventRewardArtProps {
    reward: AdventReward
    className?: string
    isTitled?: boolean
    fillsDoor?: boolean
}

export function AdventRewardArt({ reward, className, isTitled, fillsDoor }: AdventRewardArtProps): JSX.Element {
    const isFilledPortrait = !!reward.isPortrait && !!fillsDoor
    return (
        <span
            className={cn(
                'inline-flex items-center justify-center',
                isFilledPortrait && 'overflow-hidden',
                reward.isPortrait && !fillsDoor && 'rounded border-4 border-warning bg-surface-primary p-[6%]',
                className
            )}
        >
            <img
                src={reward.image.src}
                alt={isTitled ? reward.name : ''}
                className={cn('size-full', isFilledPortrait ? 'object-cover object-top' : 'object-contain')}
                decoding="async"
                draggable={false}
            />
        </span>
    )
}
