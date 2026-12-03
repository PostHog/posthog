import './meepArt.scss'

import floatingHog from '../desktop/apps/meep/assets/needs/float-1.png'

export function HogFloat({ size }: { size: number }): JSX.Element {
    return (
        <span className="MeepFloatFrame" style={{ width: size, height: size }}>
            <img className="MeepFloat" src={floatingHog} width={size} height={size} alt="" />
        </span>
    )
}
