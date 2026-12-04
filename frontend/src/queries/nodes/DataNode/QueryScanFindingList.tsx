import { QueryScanWarning } from '~/queries/schema/schema-general'

import { MessageWithInlineCode } from './MessageWithInlineCode'

export interface QueryScanFindingListProps {
    findings: QueryScanWarning[]
    /** Drops the bullet for a single finding. Only where a sibling icon already marks it, e.g. inside a LemonBanner. */
    dropBulletIfSingle?: boolean
}

export function QueryScanFindingList({ findings, dropBulletIfSingle }: QueryScanFindingListProps): JSX.Element {
    if (dropBulletIfSingle && findings.length === 1) {
        return (
            <div>
                <MessageWithInlineCode message={findings[0].message} />
            </div>
        )
    }

    return (
        <ul className="list-disc pl-5">
            {findings.map((finding, index) => (
                <li key={`${finding.kind}-${index}`}>
                    <MessageWithInlineCode message={finding.message} />
                </li>
            ))}
        </ul>
    )
}
