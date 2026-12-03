import { TodayRailIconFrame } from './TodayRailIconFrame'

const HOG =
    'M3.93 17.16L1.47 13.98L5.12 12.88L4.21 8.96L7.79 9.73L8.64 5.94L11.35 8.42L13.76 5.61L15.01 9.23C17.81 9.43 20.4 13.7 21.6 15.6c.4.85-.1 1.7-1 1.9l-2 .45C17.3 19.4 15.3 19.9 13.2 19.9H5c-1 0-1.7-.85-1.6-1.85L3.93 17.16Z'

export function IconTodayHogs(): JSX.Element {
    return (
        <TodayRailIconFrame
            name="hogs"
            mask={<circle cx="16.6" cy="13.4" r="1" fill="#000" />}
            line={() => (
                <g className="TodayRailIcon__hog">
                    <path d={HOG} />
                    <circle cx="16.6" cy="13.4" r="1" fill="currentColor" stroke="none" />
                </g>
            )}
            fill={(maskUrl) => (
                <g className="TodayRailIcon__hog" mask={maskUrl}>
                    <path d={HOG} />
                </g>
            )}
        />
    )
}
