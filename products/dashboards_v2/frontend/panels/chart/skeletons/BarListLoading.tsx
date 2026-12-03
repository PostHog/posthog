import './BarListLoading.css'

import { Skeleton } from '@posthog/quill'

const BAR_WIDTHS = ['full', '3-4', '1-2', '1-3', '1-5']

export function BarListLoading(): JSX.Element {
    return (
        <div className="BarListLoading" aria-busy="true">
            {BAR_WIDTHS.map((width, index) => (
                <div key={index} className="BarListLoading__row">
                    <Skeleton className="BarListLoading__label" />
                    <div className="BarListLoading__track">
                        <Skeleton className={`BarListLoading__bar BarListLoading__bar--${width}`} />
                    </div>
                    <Skeleton className="BarListLoading__value" />
                </div>
            ))}
        </div>
    )
}
