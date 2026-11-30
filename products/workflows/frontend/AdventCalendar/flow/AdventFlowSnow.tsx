import './AdventFlowSnow.scss'

import { memo, RefObject, useRef } from 'react'

import { useAdventFlowSnowPause } from './useAdventFlowSnowPause'

const SHEETS = [0, 1, 2]
const FLAKES_PER_TILE = 14

function flakesOf(sheet: number): { left: string; top: string }[] {
    return Array.from({ length: FLAKES_PER_TILE }, (_, index) => ({
        left: `${(index * 37 + sheet * 17) % 100}%`,
        top: `${(index * 53 + sheet * 31) % 100}%`,
    }))
}

export interface AdventFlowSnowProps {
    stage: RefObject<HTMLElement>
    isOpening: boolean
}

export const AdventFlowSnow = memo(function AdventFlowSnow({ stage, isOpening }: AdventFlowSnowProps): JSX.Element {
    const ref = useRef<HTMLDivElement>(null)
    useAdventFlowSnowPause(stage, ref, isOpening)
    return (
        <div ref={ref} className="AdventFlowSnow" aria-hidden>
            {SHEETS.map((sheet) => (
                <div key={sheet} className={`AdventFlowSnow__sheet AdventFlowSnow__sheet--${sheet}`}>
                    {['upper', 'lower'].map((tile) => (
                        <div key={tile} className={`AdventFlowSnow__tile AdventFlowSnow__tile--${tile}`}>
                            {flakesOf(sheet).map((flake, index) => (
                                <span key={index} className="AdventFlowSnow__flake" style={flake} />
                            ))}
                        </div>
                    ))}
                </div>
            ))}
        </div>
    )
})
