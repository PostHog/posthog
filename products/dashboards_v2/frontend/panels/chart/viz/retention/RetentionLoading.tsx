import './RetentionLoading.css'

import { Skeleton } from '@posthog/quill'

const ROWS = 6
const PERIODS = 8

export function RetentionLoading(): JSX.Element {
    return (
        <div className="RetentionLoading" aria-busy="true">
            {Array.from({ length: ROWS }, (_, row) => (
                <div key={row} className="RetentionLoading__row">
                    <Skeleton className="RetentionLoading__label" />
                    {Array.from({ length: PERIODS }, (_, period) =>
                        period < PERIODS - row ? (
                            <Skeleton key={period} className="RetentionLoading__cell" />
                        ) : (
                            <span key={period} className="RetentionLoading__cell" />
                        )
                    )}
                </div>
            ))}
        </div>
    )
}
