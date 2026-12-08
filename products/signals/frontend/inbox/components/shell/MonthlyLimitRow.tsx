import { useActions } from 'kea'

import { humanFriendlyCurrency } from 'lib/utils/numbers'

import { inboxUsageLogic } from '../../logics/inboxUsageLogic'

function limitLabel(limitUsd: number | null, limitPrs: number | null): string {
    if (limitUsd != null) {
        return humanFriendlyCurrency(limitUsd, 0)
    }
    return limitPrs != null ? `${limitPrs} PRs` : 'No limit'
}

/** In dollars, because a PR count needs a per-PR price that not every plan has. */
export function MonthlyLimitRow({
    limitUsd,
    limitPrs = null,
    editable,
}: {
    limitUsd: number | null
    limitPrs?: number | null
    editable: boolean
}): JSX.Element {
    const { openModal } = useActions(inboxUsageLogic)
    return (
        <div className="flex items-center gap-2 text-xs">
            <span className="text-secondary">Monthly limit</span>
            <span className="font-medium text-default tabular-nums">{limitLabel(limitUsd, limitPrs)}</span>
            {editable && (
                <button
                    type="button"
                    onClick={openModal}
                    className="text-xs text-link hover:underline cursor-pointer bg-transparent border-0 p-0"
                    data-attr="inbox-usage-edit-limit"
                >
                    Edit
                </button>
            )}
        </div>
    )
}
