import './FlameGraphLoading.css'

import { Skeleton } from '@posthog/quill'

// Each row's frames as widths, narrowing with depth like a call stack.
const ROWS = [['full'], ['3-5', '1-3'], ['2-5', '1-6', '1-5'], ['1-4', '1-12']]

export function FlameGraphLoading(): JSX.Element {
    return (
        <div className="FlameGraphLoading" aria-busy="true">
            {ROWS.map((row, depth) => (
                <div key={depth} className="FlameGraphLoading__row">
                    {row.map((width, index) => (
                        <Skeleton
                            key={index}
                            className={`FlameGraphLoading__frame FlameGraphLoading__frame--${width}`}
                        />
                    ))}
                </div>
            ))}
        </div>
    )
}
