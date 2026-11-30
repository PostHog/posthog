import { Fragment } from 'react'

import { Tooltip } from '@posthog/lemon-ui'

export interface SourceFilterPreviewFailedConditionsProps {
    /** The filter conditions an excluded record fails, as written in the expression. */
    conditions: string[] | null
}

/** Why a record is excluded: the conditions it fails, on one muted line that opens the full list on tap. */
export function SourceFilterPreviewFailedConditions({
    conditions,
}: SourceFilterPreviewFailedConditionsProps): JSX.Element | null {
    if (!conditions?.length) {
        return null
    }
    // The line clips after two lines, so a tap opens the full list on screens without hover.
    // Conditions hold the person's own filter values, so autocapture and replay must not record them.
    return (
        <Tooltip
            title={
                <span className="ph-no-capture ph-replay-block flex flex-col gap-1 font-mono text-xs" translate="no">
                    {conditions.map((condition, index) => (
                        <span key={index}>{condition}</span>
                    ))}
                </span>
            }
            placement="bottom-start"
            openOnClick
            interactive
            className="max-h-[50vh] overflow-y-auto"
        >
            <button
                type="button"
                className="ph-no-capture ph-replay-block line-clamp-2 max-w-full cursor-pointer self-start text-left text-xs text-muted"
                data-attr="signal-source-filter-preview-failed-conditions"
            >
                <span>Fails </span>
                {conditions.map((condition, index) => (
                    <Fragment key={index}>
                        {index > 0 && <span className="font-mono"> · </span>}
                        <span className="font-mono" translate="no">
                            {condition}
                        </span>
                    </Fragment>
                ))}
            </button>
        </Tooltip>
    )
}
