import './hogsArt.scss'

import { useState } from 'react'

import floatingHog from '../assets/needs/float-1.png'
import floatSheet from '../assets/needs/float-sheet.png'

function motionAllowed(): boolean {
    return window.matchMedia?.('(prefers-reduced-motion: no-preference)').matches ?? false
}

export function HogFloat({ size }: { size: number }): JSX.Element {
    const [animated] = useState(motionAllowed)
    const [ready, setReady] = useState(false)
    const show = (sheet: HTMLImageElement): void => {
        void sheet
            .decode()
            .catch(() => undefined)
            .then(() => setReady(true))
    }
    return (
        <span className="HogsFloatFrame" data-ready={ready || undefined} style={{ width: size, height: size }}>
            <img className="HogsFloat" src={floatingHog} width={size} height={size} alt="" />
            {animated && (
                <img
                    className="HogsFloatSheet"
                    src={floatSheet}
                    alt=""
                    aria-hidden
                    onLoad={(event) => show(event.currentTarget)}
                />
            )}
        </span>
    )
}
