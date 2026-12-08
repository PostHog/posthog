import './WorldMapLoading.css'

import { SkeletonSvg } from '../../ChartFrameSkeleton'

// Rough continent outlines on a 200 by 100 equirectangular grid, so the skeleton reads as a map.
const CONTINENTS = [
    'M18 18 C30 10 58 10 70 18 C74 26 64 32 58 38 C54 44 50 46 46 50 C40 48 36 42 30 40 C24 34 16 28 18 18 Z',
    'M52 54 C60 52 68 56 70 62 C70 72 64 80 60 90 C56 90 54 82 54 74 C50 68 48 60 52 54 Z',
    'M92 20 C100 14 112 16 114 22 C110 28 102 32 96 32 C92 30 90 24 92 20 Z',
    'M92 38 C102 34 116 38 118 46 C118 58 110 66 104 76 C98 74 96 64 94 56 C88 50 88 42 92 38 Z',
    'M114 18 C132 10 164 12 180 20 C184 28 172 34 164 42 C156 50 146 52 138 48 C130 46 124 38 118 34 C112 30 110 24 114 18 Z',
    'M158 66 C168 62 180 64 182 72 C180 80 170 82 162 80 C156 76 154 70 158 66 Z',
]

export function WorldMapLoading(): JSX.Element {
    return (
        <div className="WorldMapLoading" aria-busy="true">
            <SkeletonSvg viewBox="0 0 200 100" className="WorldMapLoading__map">
                {CONTINENTS.map((path) => (
                    <path key={path} d={path} fill="currentColor" />
                ))}
            </SkeletonSvg>
        </div>
    )
}
