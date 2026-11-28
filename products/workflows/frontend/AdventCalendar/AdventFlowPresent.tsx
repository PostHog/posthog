import './AdventCalendar.scss'

import { useEffect } from 'react'

import { cn } from 'lib/utils/css-classes'

import type { AdventReward } from './adventContent'
import { AdventPresent } from './AdventPresent'
import { AdventRewardArt } from './AdventRewardArt'
import { AdventTicketCount } from './AdventTicketCount'
import { ADVENT_FLOW_OPENING_MS } from './flow/AdventFlowStage'
import { AdventFlowStep, AdventFlowStepProps } from './flow/AdventFlowStep'

const HOGGY_HEIGHT = 44

function OpenPresent({ reward, isOpening }: { reward?: AdventReward | null; isOpening: boolean }): JSX.Element {
    return (
        <span className={cn('AdventFlowPresent', isOpening && 'AdventFlowPresent--opening')}>
            <span className="AdventFlowPresent__inside">
                {reward && (
                    <span
                        className="AdventFlowPresent__hoggy"
                        style={{ width: HOGGY_HEIGHT * reward.image.aspectRatio, height: HOGGY_HEIGHT }}
                    >
                        <AdventRewardArt reward={reward} className="size-full" />
                    </span>
                )}
            </span>
            <AdventPresent className="AdventFlowPresent__box size-12" />
        </span>
    )
}

export function AdventFlowPresent(step: AdventFlowStepProps): JSX.Element {
    const { node, isOpening, onOpened } = step
    const { tile } = node

    useEffect(() => {
        if (!isOpening) {
            return
        }
        const timer = window.setTimeout(onOpened, ADVENT_FLOW_OPENING_MS)
        return () => window.clearTimeout(timer)
    }, [isOpening, onOpened])

    return (
        <>
            <AdventFlowStep
                {...step}
                face={<AdventPresent className="size-12" />}
                openFace={<OpenPresent reward={node.door?.reward} isOpening={isOpening} />}
            />
            <span
                className="AdventFlowPresent__count"
                style={{ left: tile.x + tile.width / 2, top: tile.y + tile.height }}
            >
                <AdventTicketCount />
            </span>
        </>
    )
}
