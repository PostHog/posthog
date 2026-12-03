import './ProportionLoading.css'

import { Skeleton } from '@posthog/quill'

export function ProportionLoading(): JSX.Element {
    return (
        <div className="ProportionLoading" aria-busy="true">
            <Skeleton className="ProportionLoading__bar" />
            <div className="ProportionLoading__legend">
                {Array.from({ length: 3 }, (_, index) => (
                    <Skeleton key={index} className="ProportionLoading__legendItem" />
                ))}
            </div>
        </div>
    )
}
