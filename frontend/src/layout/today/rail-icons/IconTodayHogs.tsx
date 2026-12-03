import { TodayRailIconFrame } from './TodayRailIconFrame'

const HEAD =
    'M5.4 20.2H18.6C19.8 20.2 20.7 19.2 20.6 18L20.5 15.2C20.3 10.7 16.6 7.9 12 7.9S3.7 10.7 3.5 15.2L3.4 18C3.3 19.2 4.2 20.2 5.4 20.2Z'
const NOSE = 'M10.85 16.15H13.15L12 17.45Z'
const EARS = [5.6, 18.4]
const EYES = [8.8, 15.2]

function ears(id: string): JSX.Element {
    return (
        <>
            <defs>
                <mask id={id} maskUnits="userSpaceOnUse" x="0" y="0" width="24" height="24">
                    <rect width="24" height="24" fill="#fff" />
                    <path d={HEAD} fill="#000" stroke="#000" strokeWidth="2.9" />
                </mask>
            </defs>
            <g mask={`url(#${id})`}>
                {EARS.map((cx) => (
                    <circle key={cx} cx={cx} cy="9.7" r="2.6" />
                ))}
            </g>
        </>
    )
}

export function IconTodayHogs(): JSX.Element {
    return (
        <TodayRailIconFrame
            name="hogs"
            mask={
                <g fill="#000">
                    {EYES.map((cx) => (
                        <circle key={cx} cx={cx} cy="13.6" r="2.05" />
                    ))}
                    <path d={NOSE} stroke="#000" strokeWidth="0.9" strokeLinejoin="round" />
                </g>
            }
            line={(maskUrl) => (
                <g className="TodayRailIcon__hog">
                    {ears(maskUrl.slice(5, -1) + '-line-ears')}
                    <path d={HEAD} />
                    {EYES.map((cx) => (
                        <circle key={cx} cx={cx} cy="13.6" r="1.25" fill="currentColor" stroke="none" />
                    ))}
                    <path d={NOSE} fill="currentColor" strokeWidth="0.9" />
                </g>
            )}
            fill={(maskUrl) => (
                <g className="TodayRailIcon__hog">
                    {ears(maskUrl.slice(5, -1) + '-fill-ears')}
                    <path d={HEAD} mask={maskUrl} />
                    {EYES.map((cx) => (
                        <circle key={cx} cx={cx} cy="13.6" r="1" stroke="none" />
                    ))}
                </g>
            )}
        />
    )
}
