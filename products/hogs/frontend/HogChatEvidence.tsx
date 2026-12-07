import './hogChatEvent.scss'

import type { HogGoalFindingApi } from './generated/api.schemas'
import { evidenceChange } from './hogChatEvent'

export function HogChatEvidence({ finding }: { finding: HogGoalFindingApi }): JSX.Element | null {
    if (!finding.evidence.length) {
        return null
    }
    return (
        <ul className="HogsChatEvidence__rows">
            {finding.evidence.map((row) => {
                const change = evidenceChange(row)
                return (
                    <li key={row.segment_row_id}>
                        <span className="HogsChatEvidence__what">{row.what}</span>
                        <span className="HogsChatEvidence__change">
                            <span className="sr-only">
                                From {change.before} to {change.after}
                            </span>
                            <strong aria-hidden>
                                {change.before} → {change.after}
                            </strong>
                        </span>
                        <span className="HogsChatEvidence__period">{row.period}</span>
                    </li>
                )
            })}
        </ul>
    )
}
