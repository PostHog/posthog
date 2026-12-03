import './hogsArt.scss'

import floatingHog from '../assets/needs/float-1.png'

export function HogFloat({ size }: { size: number }): JSX.Element {
    return (
        <span className="HogsFloatFrame" style={{ width: size, height: size }}>
            <img className="HogsFloat" src={floatingHog} width={size} height={size} alt="" />
        </span>
    )
}
